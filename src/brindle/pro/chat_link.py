"""Team chat's link to the server (docs/design/team-chat/spec.md, sections 5.2 and 5.3).

``ChatApi`` is the one place a chat route's path is written: one method per server contract
the daemon calls. ``ChatLink`` is the daemon's one link per account: thin events in over the
delivery socket, content by a fetch by sequence into the device cache (``brindle.chat_cache``).
``ChatTransport`` opens the delivery socket with ``live_docs.WsConnection`` and the token of
``live_docs._bearer``. Card f3 builds the link; each later card fills its own ``ChatApi``
methods (section 3.1).

``AccountLink`` is what the daemon starts (``start_chat_link`` in ``daemon/lifecycle.py``): the
link for whoever is signed in. Writes leave through the outbox (``plan_outbox.deliver_chat``),
one row per idempotency key, in order per conversation.
"""

from __future__ import annotations

import asyncio
import base64
import json
import logging
import random
import re
import threading
import time
import urllib.parse
from collections import deque
from collections.abc import Awaitable, Callable, Iterator
from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from brindle import chat_cache
from brindle.db import DB
from brindle.pro import live_docs

PAGE = 100          # events per catch-up page (section 5.3)
THREAD_PAGES = 10   # default page budget for interactive thread reads
DIRECTORY_KEPT_SECONDS = 30

log = logging.getLogger(__name__)


def _pasted_library_doc(text: str, api: ChatApi) -> str | None:
    """Library metadata for a queued message, as its own account. A lookup that failed for the moment
    raises ``ChatLookupUnanswered``; a permanent answer gives None."""
    from brindle import plan_outbox
    from brindle.pro import analysis_docs, auth, shared_reader

    org = api.org
    urls = re.findall(r'''(?<![\w:/])(?:brindle://(?:doc|plan)/|https://plans\.pawdelta\.com/)[^\s<>\[\]()"'`*]+''', text)
    remaining = 3  # one message carries one attachment; bound the work for long lists of links
    for url in dict.fromkeys(url.rstrip(".,;!?:") for url in urls):
        doc_match = re.fullmatch(rf"brindle://doc/({shared_reader.DOC_ID.pattern})(?:\?org=([^?]+))?", url)
        token_match = re.fullmatch(r"(?:brindle://plan/|https://plans\.pawdelta\.com/)"
                                   rf"(?:b/|(?:[A-Za-z0-9_-]{{1,100}}/){{2,3}})({shared_reader.LINK_TOKEN.pattern})/?", url)
        if not token_match and (not doc_match or doc_match[2] not in (None, org)):
            continue
        if not remaining:
            break
        remaining -= 1
        try:
            pin = api.library_pin()
            if token_match:
                plan = analysis_docs.api("GET", f"/share-links/{token_match[1]}/design", **pin)
                doc = plan.get("doc_id")
                if not isinstance(doc, str) or not shared_reader.DOC_ID.fullmatch(doc) or plan.get("org_id") not in (None, org):
                    continue
            else:
                doc = doc_match[1]
            item = analysis_docs.api("GET", analysis_docs._doc_path(doc), **pin)
            scope = item.get("scope") or {}
            if (item and item.get("org_id") in (None, org) and scope.get("org") in (None, org)
                    and (scope.get("kind") != "org" or scope.get("id") == org)):
                return doc
        except analysis_docs.Refused as e:
            if (e.status in (401, 408, 429) or e.status >= 500
                    or analysis_docs.temporary_refusal_status(e.status, e.code) is not None):
                raise plan_outbox.ChatLookupUnanswered from e
            if e.status not in (403, 404):
                break
        except (auth.AuthError, analysis_docs.SignInBusy, analysis_docs.SignInUnconfirmed, ChatError) as e:
            raise plan_outbox.ChatLookupUnanswered from e      # offline, or the sign-in can't be used yet
        except Exception:  # noqa: BLE001 - anything else would not change: send the original text
            break
    return None


def fill_thread(db: DB, org: str, conv: str, root: int, fetch: Callable[[int, int], dict],
                keep: Callable[[dict, int], int | None], *, live: Callable[[], bool],
                through: int | None = None, max_pages: int = THREAD_PAGES) -> int:
    """Read thread ``root``'s replies from the server into the cache, a page at a time past the newest
    reply the cache holds, until reply ``through`` is cached (with none, until the server has no more),
    and at most ``max_pages`` pages. ``fetch(after, limit)`` reads a page; ``keep(page, asked)``
    applies it under the caller's own lock, ``asked`` being the log's ``have`` from before the read, and
    gives how many replies were new, or None to stop: it checks ``live()`` (``ChatLink.still_member``,
    taken when the reading began) under that lock first. Each page is read only while ``live()`` holds
    and the cache still has the conversation and the root, and the reading stops once a page moves it no
    further: past the newest reply the page held, as the cache leaves out those past retention. How many
    were new."""
    new = at = 0
    for _ in range(max_pages):
        row = chat_cache.conv_row(db, org, conv)
        if row is None or row.get("ended_at") or int(root) < int(row.get("floor") or 0) or not live():
            break           # left, removed or cut since the reading began: nothing more is read for it
        head = max(at, chat_cache.thread_head(db, org, conv, root))
        # An edit applied while the page is read can be newer than its text: what the log had first.
        page = fetch(head, PAGE) or {}
        got = keep(page, int(row.get("have") or 0))
        if got is None:
            break
        new += got
        at = max([chat_cache.thread_head(db, org, conv, root), *(
            m["seq"] for m in page.get("replies") or [] if isinstance(m, dict) and isinstance(m.get("seq"), int))])
        if not page.get("more") or at <= head or (through is not None and at >= through):
            break
    return new


class ChatError(RuntimeError):
    """A server refusal: the server's code (``not_a_member``, ``chat_off``, ...) and status."""

    def __init__(self, status: int, code: str, message: str = "", reply: dict | None = None) -> None:
        super().__init__(f"{code} (HTTP {status}){': ' + message if message else ''}")
        self.status, self.code = status, code
        self.reply = reply or {}


def accepted_here(view: dict, request: str, device: str) -> bool:
    """Whether the working request was accepted by its assignee on ``device``. The server records who
    acted in the request's exchange, from the authenticated caller; another person's or another
    device's accept is theirs, and is never claimed."""
    if view.get("request") != request or view.get("state") != "working":
        return False
    accepted = [e for e in view.get("exchange") or [] if isinstance(e, dict) and e.get("type") == "accepted"]
    by = accepted[-1].get("by") if accepted else None
    return _acted_here(by, (view.get("to") or {}).get("sub"), device)


def _acted_here(by: Any, sub: str | None, device: str) -> bool:
    return (isinstance(by, dict) and by.get("kind") == "person" and bool(sub)
            and by.get("sub") == sub and by.get("device") == device)


def _settled_here(view: dict, request: str, action: str, sub: str | None, device: str) -> bool:
    if view.get("request") != request or (view.get("to") or {}).get("sub") != sub:
        return False
    if action == "accept":
        if view.get("state") != "completed" or view.get("offer") not in ("plan", "part"):
            return False
        event_type = "accepted"
    else:
        if view.get("state") != "rejected":
            return False
        event_type = "rejected"
    exchange = view.get("exchange") or []
    last = exchange[-1] if exchange else None
    return isinstance(last, dict) and last.get("type") == event_type and _acted_here(last.get("by"), sub, device)


def channel(org: str, conv: str) -> str:
    """A conversation's delivery channel: each segment the id with ``_`` written as ``-``."""
    return f"/chat/{org.replace('_', '-')}/c/{conv.replace('_', '-')}"


def person_channel(org: str, sub: str) -> str:
    return f"/chat/{org.replace('_', '-')}/p/{sub.replace('_', '-')}"


# -- the server's routes ---------------------------------------------------------------------------

# The two reads that answer with a file's bytes (``ChatApi.photo`` and ``ChatApi.file``). Every other
# answer is JSON, and one that isn't did not come from the chat server (``ChatApi._request``).
_BYTES = re.compile(r"/chat/(?:people/[^/?]+/photo|conversations/[^/?]+/files/[^/?]+)$")


class ChatApi:
    """One method per server contract (section 5.2). Each call is blocking: callers on the daemon's
    event loop run it in a worker thread (section 5.1)."""

    def __init__(self, org: str, *, session: Callable[[], tuple[Any, Any]] | None = None,
                 device: Callable[[], str] = chat_cache.device_id) -> None:
        self.org = org
        self._session = session
        self._device = device
        self.pinned_sub: str | None = None      # the one subject this api may send for (set by its link)
        # The sign-in (``auth.signin_generation``) the link was started for, set by AccountLink: a login,
        # logout or org switch since then ends what the link may send, even when the same person is back.
        self.pinned_signin: str | None = None
        self.on_replaced: Callable[[], None] | None = None  # from any thread: the sign-in was replaced

    def _only_pinned_account(self) -> None:
        """Refuse to send with credentials of anyone but the pinned subject, or for a sign-in replaced
        since the link started. The refusal is a 503, which leaves an outbox row waiting until the account
        link has followed the sign-in (and retired what a sign-out ends) instead of refusing it here."""
        from brindle.pro import analysis_docs, auth

        if self.pinned_sub is None:
            return
        try:
            account = signed_in_account()
        except analysis_docs.SignInBusy:
            raise ChatError(503, "chat_connecting", "the sign-in could not be read") from None
        replaced = account != (self.org, self.pinned_sub)
        if not replaced and self.pinned_signin is not None:
            try:
                replaced = auth.signin_generation() != self.pinned_signin
            except OSError:     # unknown is not replaced: nothing is sent until it is known
                raise ChatError(503, "chat_connecting", "the sign-in could not be read") from None
        if replaced:
            if self.on_replaced is not None:
                self.on_replaced()
            raise ChatError(503, "account_changed", "the signed-in account is not the one this link is for")

    def _record_is_pinned(self, client: Any) -> Callable[[dict], bool]:
        """For ``auth.authed``: whether the stored record it is about to send with is the pinned subject's
        (read from the very store it uses, so a cold store changed since the check above is caught)."""
        def same(record: dict) -> bool:
            from brindle.pro import license

            try:
                ent = license.verify(record.get("entitlement") or "", issuer=getattr(client, "base", None))
            except Exception:  # noqa: BLE001 - a record whose owner can't be told is not the pinned one
                return False
            return (ent.org_id, ent.sub) == (self.org, self.pinned_sub)

        return same

    def library_pin(self) -> dict:
        """The credentials for a Library call made for this link's person (``analysis_docs.api``'s
        ``client``, ``store`` and ``expect``): the signed-in account is checked after they are taken, and
        ``auth.authed`` sends only with a record that is the pinned subject's. Unpinned: nothing to add."""
        from brindle.pro import analysis_docs

        if self.pinned_sub is None:
            return {}
        client, store = (self._session or analysis_docs._session)()
        self._only_pinned_account()
        return {"client": client, "store": store, "expect": self._record_is_pinned(client)}

    def bearer(self) -> tuple[str, str]:
        """The base address and an access token for the delivery socket. Pinned, the token is the pinned
        subject's or none: the sign-in is checked before the token is taken and again after it (warm), or
        the record it is read from (and the one after a renewal) is, as ``_request`` does for a call."""
        from brindle.pro import analysis_docs, auth

        if self.pinned_sub is None:
            return live_docs._bearer()
        client, store = (self._session or analysis_docs._session)()
        analysis_docs.require_entitlement(store)
        self._only_pinned_account()
        warm = auth.warm_access(client, store)
        if warm is not None:
            self._only_pinned_account()
            return client.base, warm
        same = self._record_is_pinned(client)
        cur = store.load() or {}
        if not same(cur):
            raise ChatError(503, "account_changed", "the stored sign-in is not the one this link is for")
        if not cur.get("refresh_token"):
            raise ChatError(401, "not_logged_in", "not logged in to brindle Pro")
        if float(cur.get("access_expires_at") or 0) <= time.time() + auth.ACCESS_SLACK:
            auth.refresh(client, store, cur)
            cur = store.load() or {}
            if not same(cur):
                raise ChatError(503, "account_changed", "the stored sign-in is not the one this link is for")
        return client.base, cur.get("access_token") or ""

    def _call(self, method: str, tail: str, body: dict | None = None, **extra: Any) -> dict:
        """``/orgs/<org>/chat<tail>`` as the signed-in account, with the device id."""
        from brindle.pro import auth

        return self._request(method, f"/orgs/{self.org}/chat{tail}",
                             auth.JSONBody(body) if body is not None else None, **extra)

    def _request(self, method: str, path: str, form: dict | None, **extra: Any) -> dict:
        """``path`` as the signed-in account, with the device id; a refusal raises ``ChatError``. So does
        an answer that is not JSON (a web page, a proxy's notice) where bytes were not asked for
        (``_BYTES``): it is not the chat server's word, whatever its status, and nothing is settled by it.
        ``extra``: for ``auth.authed``."""
        from brindle.pro import analysis_docs, auth

        client, store = (self._session or analysis_docs._session)()
        self._only_pinned_account()      # after the credentials are taken: they are not newer than this check
        if self.pinned_sub is not None:
            extra["expect"] = self._record_is_pinned(client)
        try:
            status, reply = auth.authed(client, store, method, path, form,
                                        headers={"X-Brindle-Device-Id": self._device()}, **extra)
        except auth.AuthError as e:
            if e.code != "record_changed" or self.pinned_sub is None:
                raise
            raise ChatError(503, "account_changed", "the stored sign-in is not the one this link is for") from None
        if status >= 400:
            code = reply.get("error") if isinstance(reply.get("error"), str) else f"http_{status}"
            raise ChatError(status, code, str(reply.get("error_description") or ""), reply)
        if isinstance(reply.get(auth.BINARY_KEY), bytes) and not (method == "GET" and _BYTES.search(path)):
            raise ChatError(502, "bad_reply", "the answer was not the chat server's")
        return reply

    # f3
    def device_id(self) -> str:
        return self._device()

    def base(self) -> str:
        """The server's base address (``https://host/api/brindle/v1``)."""
        from brindle.pro import analysis_docs

        client, _store = (self._session or analysis_docs._session)()
        return client.base

    def bootstrap(self) -> dict:
        return self._call("GET", "")

    def presence(self, wanted: Callable[[], bool]) -> None:
        """``wanted``: asked right before it is sent, however long the token took."""
        self._call("PUT", "/presence", {}, wanted=wanted)

    def register_device(self) -> None:
        """The device record's public key: the install's Ed25519 key, the one the device id is made from."""
        import base64
        import platform

        from brindle.pro import audit_chain

        public = audit_chain.public_key_hex()
        if not public:
            raise RuntimeError("this install has no signing key")
        self._call("PUT", "/device", {"device_id": self._device(), "name": platform.node()[:64] or "brindle",
                                      "public_key": base64.b64encode(bytes.fromhex(public)).decode("ascii")})

    def person_events(self, after: int) -> dict:
        return self._call("GET", f"/me/events?{urllib.parse.urlencode({'after': int(after)})}")

    def events(self, conv: str, after: int, limit: int = PAGE) -> dict:
        query = urllib.parse.urlencode({"after": int(after), "limit": int(limit)})
        return self._call("GET", f"/conversations/{conv}/events?{query}")

    def send(self, conv: str, send: dict) -> dict:
        """Called only by the outbox (section 5.5); ``send`` carries its ``idempotency_key``. The server
        answers a message it took with its sequence in the conversation: an answer without one (an empty
        object, another service's JSON) is not that, and the row keeps waiting to be sent again."""
        reply = self._call("POST", f"/conversations/{conv}/messages", send)
        if type(reply.get("seq")) is not int or reply["seq"] < 1:
            raise ChatError(502, "bad_reply", "the server did not answer with the message's sequence")
        return reply

    def outbox_send(self, conv: str, tail: str, body: dict) -> dict:
        """One outbox row's server call, by its tail below the conversation (section 5.5). Each card
        that writes a kind of row adds its tails here. Nothing is sent as a session: a message an earlier
        version queued as one is refused (never re-attributed to the person), and a request or an act goes
        as the person."""
        if tail == "/messages":
            if "as" in body:
                raise ChatError(400, "session_posting_removed", "sessions no longer post in Team chat")
            return self.send(conv, body)
        body = {k: v for k, v in body.items() if k != "as"}
        if tail.startswith("/messages/"):
            target = tail[len("/messages/"):]
            if target.endswith("/passed"):
                return {}       # Pass-on was removed: a row queued before is dropped unsent.
            # Older daemons queued nonpositive sequences. Refuse just that row so delivery continues.
            try:
                seq = int(target) if target.isdecimal() else 0
            except ValueError:
                seq = 0
            if seq < 1:
                raise ChatError(400, "invalid", "invalid message sequence")
            # c1: an edit ({"text", "root"?}) or a delete ({"delete": true, "root"?}) of the author's
            # message. Neither route takes a key: a repeat of either changes nothing more.
            root = body.get("root")
            if body.get("delete"):
                return self.delete_message(conv, seq, root)
            return self.edit(conv, seq, str(body.get("text") or ""), root)
        # c2: a read marker ({"read_seq", "root"?}) and preferences ({"muted"?, "follow"?}); a repeat of
        # either changes nothing more (the marker never moves back).
        if tail == "/read":
            return self.set_read(conv, int(body.get("read_seq") or 0), body.get("root"))
        if tail == "/prefs":
            # The route takes no key (it refuses fields it does not know).
            return self.set_prefs(conv, {k: body[k] for k in ("muted", "follow") if k in body})
        # a3: an act on a work request in the conversation ({"action", "expect", ...}).
        if tail.startswith("/requests/") and tail.endswith("/act"):
            return self.act(tail[len("/requests/"):-len("/act")], body)
        # s2: a supervisor's work request (team_send_work_request), and its act on one (team_request_status,
        # through card a3's ``act``), both sent as the person. The act route takes no key (it refuses fields
        # it does not know) and its ``expect`` makes a repeat change nothing more.
        if tail == "/requests":
            return self.send_request(conv, body)
        if tail.startswith("/act/") and tail[len("/act/"):]:
            return self.act(tail[len("/act/"):], {k: v for k, v in body.items() if k != "idempotency_key"})
        # l2: a file (kind "file"), sent before the message that names it, from the masked copy in the
        # conversation's folder; and a decision shared to the Library (kind "decision", doc <org>/library).
        if tail == "/files":
            return self.send_file(conv, body)
        if tail == "/library":
            return self.share_decision(body)
        raise ValueError(f"the chat outbox has no route for {tail!r}")

    def send_file(self, conv: str, body: dict) -> dict:
        """A ``file`` row's upload: ``{"id": the server's file id}``, which the row keeps and the message
        that names it is sent with. The bytes stay in the folder, kept under that id for downloads."""
        import hashlib

        from brindle import plan_outbox
        from brindle.daemon.routes_chat import conversation_write
        from brindle.service.errors import ServiceError

        link = active()
        live = link.still_member(conv, cached=True) if link and link.api is self else None
        owner = (link.expected_sub or link.me.get("sub")) if link else None
        key = body.get("idempotency_key")
        path = Path(str(body.get("path") or ""))
        try:
            data = path.read_bytes()
        except OSError:     # the copy is gone: the row is refused (and so the message that names it)
            raise ChatError(400, "file_missing", "the file's copy is no longer on this machine", {}) from None
        if len(data) != body.get("size") or hashlib.sha256(data).hexdigest() != body.get("sha256"):
            raise ChatError(400, "file_changed", "the staged copy changed, attach the file again", {})
        made = self.upload_file(conv, str(body.get("name") or path.name), data,
                                str(body.get("type") or "application/octet-stream"), key).get("file") or {}
        file = made.get("id")
        if not isinstance(file, str) or not file:
            raise ChatError(502, "bad_reply", "the server did not answer with a file id", made)
        if link is None or live is None or not owner or not key:
            return {"id": file}
        db = DB()
        try:
            with conversation_write(db, owner, link, conv, live):
                row = plan_outbox.chat_row_in_doc(db, owner, f"{self.org}/{conv}", key)
                if (row and row["state"] == "waiting" and row["kind"] == "file"
                        and row["tail"] == "/files" and row["body"].get("path") == str(path)):
                    chat_cache.keep_file(db, self.org, conv, file, str(path), name=str(made.get("name") or ""),
                                         type=str(made.get("type") or ""), size=len(data),
                                         sha256=str(body.get("sha256") or ""))
        except ServiceError:
            # The server accepted the upload, but this membership no longer owns the copy.
            pass
        finally:
            db.conn.close()
        return {"id": file}

    # c1
    def page(self, conv: str, before: int | None = None, limit: int = 50) -> dict:
        query = {"limit": int(limit), **({"before": int(before)} if before is not None else {})}
        return self._call("GET", f"/conversations/{conv}/messages?{urllib.parse.urlencode(query)}")

    def around(self, conv: str, seq: int, n: int = 10) -> dict:
        query = urllib.parse.urlencode({"around": int(n)})
        return self._call("GET", f"/conversations/{conv}/messages/{int(seq)}?{query}")

    def thread(self, conv: str, root: int, after: int = 0, limit: int = 50) -> dict:
        query = urllib.parse.urlencode({"after": int(after), "limit": int(limit)})
        return self._call("GET", f"/conversations/{conv}/threads/{int(root)}?{query}")

    def edit(self, conv: str, seq: int, text: str, root: int | None = None) -> dict:
        body: dict = {"text": text, **({"root": int(root)} if root else {})}
        return self._call("PATCH", f"/conversations/{conv}/messages/{int(seq)}", body)

    def react(self, conv: str, seq: int, emoji: str, on: bool, root: int | None = None, *,
              wanted: Callable[[], bool] | None = None) -> dict:
        """``wanted``: asked right before it is sent, however long the token took."""
        body = {"emoji": emoji, "on": on, **({"root": root} if root is not None else {})}
        return self._call("PUT", f"/conversations/{conv}/messages/{int(seq)}/reactions", body, wanted=wanted)

    def delete_message(self, conv: str, seq: int, root: int | None = None) -> dict:
        query = f"?{urllib.parse.urlencode({'root': int(root)})}" if root else ""
        return self._call("DELETE", f"/conversations/{conv}/messages/{int(seq)}{query}")

    def create_conv(self, body: dict) -> dict:
        return self._call("POST", "/conversations", body)

    def open_channels(self) -> dict:
        return self._call("GET", "/conversations?scope=open")

    def threads(self) -> dict:
        return self._call("GET", "/threads")

    def conversation(self, conv: str) -> dict:
        """``{"conversation": Conv, "members": n}``: the one read that gives a conversation's
        ``version``, which a change to it must name (``if_version``)."""
        return self._call("GET", f"/conversations/{conv}")

    def patch_conv(self, conv: str, body: dict) -> dict:
        return self._call("PATCH", f"/conversations/{conv}", body)

    def members(self, conv: str, plan: str | None = None) -> dict:
        query = "?" + urllib.parse.urlencode({"plan": plan}) if plan else ""
        return self._call("GET", f"/conversations/{conv}/members{query}")

    def plans(self, conv: str) -> list[dict]:
        plans: list[dict] = []
        after = ""
        while True:
            query = f"?{urllib.parse.urlencode({'after': after})}" if after else ""
            try:
                page = self._call("GET", f"/conversations/{conv}/plans{query}")
            except ChatError as e:
                # The older server's router has no such endpoint. A membership refusal has its own code.
                if not after and e.status == 404 and e.code == "http_404":
                    return []
                raise
            rows, more = page.get("plans"), page.get("more")
            if not isinstance(rows, list) or not isinstance(more, bool) or any(not isinstance(row, dict) for row in rows):
                raise ChatError(502, "bad_reply", "the server did not return a page of channel plans")
            plans.extend(rows)
            if not more:
                return plans
            cursor = rows[-1].get("id") if rows else None
            if not isinstance(cursor, str) or cursor <= after:
                raise ChatError(502, "bad_reply", "the channel plans cursor did not advance")
            after = cursor

    def add_member(self, conv: str, add: list[dict], notify_seq: int | None = None) -> dict:
        body: dict = {"add": add, **({"notify_seq": int(notify_seq)} if notify_seq else {})}
        return self._call("POST", f"/conversations/{conv}/members", body)

    def remove_member(self, conv: str, sub: str) -> dict:
        return self._call("DELETE", f"/conversations/{conv}/members/{urllib.parse.quote(sub, safe='')}")

    def set_links(self, conv: str, repos: list[str], if_version: int) -> dict:
        """The conversation's repository links. The server must have seen each address from one of the
        person's machines (server.md, "Settle 2"), so they are reported before the links are set."""
        if repos:
            self._call("POST", "/repos", {"repos": list(repos)})
        return self._call("PUT", f"/conversations/{conv}/links", {"repos": list(repos), "if_version": int(if_version)})

    def people(self, q: str, conv: str | None = None) -> dict:
        query = {"q": q, **({"conv": conv} if conv else {})}
        return self._call("GET", f"/people?{urllib.parse.urlencode(query)}")

    def search(self, args: dict) -> dict:
        return self._call("POST", "/search", args)

    # c2
    def set_read(self, conv: str, read_seq: int, root: int | None = None) -> dict:
        """Move the read marker forward (never back): ``{"read_seq", "mentions"}``."""
        body: dict = {"read_seq": int(read_seq), **({"root": int(root)} if root else {})}
        return self._call("PUT", f"/conversations/{conv}/read", body)

    def set_prefs(self, conv: str, body: dict) -> dict:
        """Mute a conversation, or follow a thread in it: ``{"prefs": {"muted", "follow"?}}``."""
        return self._call("PUT", f"/conversations/{conv}/prefs", body)

    def set_me(self, body: dict) -> dict:
        """The person's handle and notification settings: ``{"me": Me}``."""
        return self._call("PUT", "/me", body)

    def set_photo(self, image: str | None) -> dict:
        if image is None:
            return self._call("DELETE", "/me/photo")
        return self._call("PUT", "/me/photo", {"image": image})

    def photo(self, sub: str) -> bytes | None:
        from brindle.pro import auth

        try:
            data = self._call("GET", f"/people/{urllib.parse.quote(sub, safe='')}/photo").get(auth.BINARY_KEY)
        except ChatError as e:
            if e.status != 404:
                raise
            return None
        return data if isinstance(data, bytes) else None

    # s2
    def session_status(self, session: str, body: dict) -> dict:
        """A session's status (``event`` start, state, milestone, renew or finish): ``{"tag", "expires_at",
        "session_conv"}``; 409 ``tag_taken`` with ``suggest`` when another live session holds the tag."""
        return self._call("PUT", f"/sessions/{urllib.parse.quote(session, safe='')}", body)

    def log_read(self, owner: str, device: str, session: str, via: str, after: int = 0) -> dict:
        """The person's own session log, read through channel ``via``: ``{"events", "head", "more"}``."""
        path = "/".join(urllib.parse.quote(part, safe="") for part in (owner, device, session))
        query = urllib.parse.urlencode({"via": via, "after": int(after), "limit": PAGE})
        return self._call("GET", f"/sessions/{path}/log?{query}")

    def log_delete(self, session: str) -> dict:
        return self._call("DELETE", f"/sessions/{urllib.parse.quote(session, safe='')}/log")

    def send_request(self, conv: str, body: dict) -> dict:
        """A work request posted in a conversation (``{"to", "title", "text", "about"?, ...}``)."""
        return self._call("POST", f"/conversations/{conv}/requests", body)

    # l2
    def upload_file(self, conv: str, name: str, data: bytes, type: str, key: str | None = None) -> dict:
        """The file's bytes (already masked), attached later by naming its id in a ``Send``:
        ``{"file": {"id", "name", "size", "type"}}``. ``key``: the outbox row's, so an upload whose answer
        was lost and is sent again is answered with the first file."""
        import hashlib

        from brindle.pro import auth

        query = urllib.parse.urlencode({"name": name, "type": type, "sha256": hashlib.sha256(data).hexdigest(),
                                        **({"idempotency_key": key} if key else {})})
        return self._request("POST", f"/orgs/{self.org}/chat/conversations/{conv}/files?{query}",
                             auth.RawBody(data, "application/octet-stream"))

    def file(self, conv: str, file: str) -> bytes:
        """A file's bytes; the server checks membership on every call."""
        from brindle.pro import auth

        reply = self._call("GET", f"/conversations/{conv}/files/{urllib.parse.quote(file, safe='')}")
        data = reply.get(auth.BINARY_KEY)
        if not isinstance(data, bytes):
            raise ChatError(502, "bad_reply", "the server did not answer with the file's bytes", reply)
        return data

    def library_links(self, doc: str) -> dict:
        """The messages that link a Library item, in conversations the person is in:
        ``{"links": [{"conv", "name", "seq", "root", "at", "by"}]}``."""
        return self._call("GET", f"/library/{urllib.parse.quote(doc, safe='')}/links")

    def share_decision(self, body: dict) -> dict:
        """A decision recorded on this machine, stored in the organization's Library (outbox kind
        ``decision``) so a teammate's search finds it: ``{"id": doc id}``. The row's key goes as the
        create's ``idempotency_key``, so a repeat whose answer was lost is answered with the first doc.
        An outside agent's Library proposal a person accepted (UC-84) is created the same way, named by
        its ``name`` (``proposal.md``).

        A repository's decision (no ``name``) goes only while a live channel of the org still links the
        repository its ``repo`` names, read again now: the link can be lost after the row was queued, and
        a row naming no repository has no link. A matching cached link owed a read leaves the row
        waiting. With no link the row is refused (409 ``unlinked_repo``). The session's privacy switch
        can also withdraw the row (``knowledge.send_decision``)."""
        from brindle import knowledge, plan_outbox

        if not body.get("name"):
            db = DB()
            try:
                def send_linked() -> dict:
                    state = chat_cache.repo_link_state(db, self.org, body.get("repo"))
                    if state == "pending":
                        raise plan_outbox.ChatDeliveryDeferred
                    if state == "unlinked":
                        raise ChatError(409, "unlinked_repo",
                                        "no live channel of the organization links this repository", {})
                    return self._create_decision(body)

                return knowledge.send_decision(db, self.org, body.get("idempotency_key"), send_linked)
            finally:
                db.conn.close()
        return self._create_decision(body)

    def _create_decision(self, body: dict) -> dict:
        from brindle.pro import auth

        name = str(body.get("name") or "decision.md")
        made = self._request("POST", "/analysis-docs", auth.JSONBody({
            "scope": {"kind": "org", "id": self.org}, "title": str(body.get("title") or "Decision")[:120],
            "files": [{"name": name if re.fullmatch(r"[a-z_]{1,32}\.md", name) else "decision.md",
                       "md": str(body.get("text") or body.get("title") or "")}],
            "source": {"kind": "request", "ref": str(body.get("ref") or "decision")[:120]},
            **({"idempotency_key": body["idempotency_key"]} if body.get("idempotency_key") else {})}))
        return {"id": made.get("id") or made.get("doc_id")}

    # r2
    def settings(self) -> dict:
        """The organization's chat switches: ``{"settings", "version", "available", "why_off"?}``."""
        return self._call("GET", "/settings")

    def put_settings(self, body: dict) -> dict:
        """Change the chat switches (``if_version`` from :meth:`settings`): ``{"settings", "version"}``."""
        return self._call("PUT", "/settings", body)

    def order(self, conv: str) -> dict:
        """A channel's board order: ``{"columns", "version", "changed_by", "changed_at"}``."""
        return self._call("GET", f"/conversations/{conv}/order")

    def put_order(self, conv: str, body: dict) -> dict:
        """Save the board order whole (``{"columns", "if_version"}``); 409 ``conflict`` on a lost race."""
        return self._call("PUT", f"/conversations/{conv}/order",
                          {"columns": body.get("columns") or {}, "if_version": int(body.get("if_version") or 0)})

    def push_index(self, body: dict) -> dict:
        """A repository's read-only rules index (``{"repo", "hash", "rules"}``): ``{"stored"}`` or ``{"unchanged"}``."""
        return self._call("PUT", "/repos/index", body)

    def findings(self, repo: str) -> dict:
        """The repository's pooled finding keys (``{"findings": [{"key", "summary"}]}``)."""
        return self._call("GET", f"/findings?{urllib.parse.urlencode({'repo': repo})}")

    def upload_findings(self, repo: str, findings: list[dict]) -> dict:
        """A review's grouped findings (at most 50): ``{"counted", "suggested"}`` (section 5.17)."""
        return self._call("POST", "/findings", {"repo": repo, "findings": list(findings)[:50]})

    def suggestions(self) -> dict:
        """The team's undecided rule suggestions: ``{"suggestions": [{"suggestion", "text", "repo", "branches",
        "people", "at"}]}``. A server without the list answers 404."""
        return self._call("GET", "/suggestions")

    def decide(self, suggestion: str, body: dict) -> dict:
        """A person's decision on a suggestion: ``{"decided", "rule"?, "apply_in_repo"?}``. Never sent a ``conv``
        for a team suggestion (the server refuses one); an outside agent's proposal still takes its ``conv``."""
        path = f"/suggestions/{urllib.parse.quote(suggestion, safe='')}/decide"
        fields = ("action", "scope", "text", "conv", "expect_undecided", "expect")
        return self._call("POST", path, {k: body[k] for k in fields if body.get(k) is not None})

    # a3
    def requests(self, role: str | None = None, open_only: bool = False, cursor: str | None = None) -> dict:
        """``{"requests": [Request], "more", "cursor"?}``: the work requests sent to the person (role
        "assignee", the default) or by them ("sender")."""
        query = {**({"role": role} if role else {}), **({"open": "true"} if open_only else {}),
                 **({"cursor": cursor} if cursor else {})}
        return self._call("GET", "/requests" + (f"?{urllib.parse.urlencode(query)}" if query else ""))

    def request(self, request: str) -> dict:
        return self._call("GET", f"/requests/{urllib.parse.quote(request, safe='')}")

    def act(self, request: str, body: dict) -> dict:
        """Called by the outbox (kind "request"): accept, reject, cancel, ... with ``expect``, the state
        the person saw; and, waited on, by a person's decision on an outside agent's proposal (r2's
        decide route). The route takes no key (it refuses fields it does not know): a repeat answers
        ``request_settled``; the server's exchange can confirm an answer committed before the outbox
        recorded its receipt."""
        fields = ("action", "expect", "reason", "text", "summary")
        try:
            return self._call("POST", f"/requests/{urllib.parse.quote(request, safe='')}/act",
                              {k: body[k] for k in fields if k in body})
        except ChatError as e:
            action = body.get("action")
            if action in ("accept", "reject") and e.status == 409 and e.code == "request_settled":
                view = self.request(request).get("request") or {}
                device = self.device_id()
                if ((action == "accept" and accepted_here(view, request, device))
                        or _settled_here(view, request, action, self.pinned_sub, device)):
                    return {"request": view}
            raise

    def agents(self) -> dict:
        return self._call("GET", "/agents")

    def create_agent(self, body: dict) -> dict:
        """``{"agent": Agent, "token"}``: the token is shown once."""
        return self._call("POST", "/agents", body)

    def patch_agent(self, agent: str, body: dict) -> dict:
        return self._call("PATCH", f"/agents/{urllib.parse.quote(agent, safe='')}", body)

    def rotate_agent(self, agent: str) -> dict:
        return self._call("POST", f"/agents/{urllib.parse.quote(agent, safe='')}/rotate")

    def revoke_agent(self, agent: str) -> dict:
        return self._call("DELETE", f"/agents/{urllib.parse.quote(agent, safe='')}")

    # b2 (server.md, "Settle 8"): the address to open in the person's browser, or the link state
    def slack(self) -> dict:
        """The organization's Slack connection: ``{"connected", "team", "connected_by", "connected_at",
        "user_linked"}``."""
        return self._call("GET", "/slack")

    def slack_connect(self) -> dict:
        """``{"url"}``: Slack's address for installing the app, opened in the person's browser."""
        return self._call("POST", "/slack/connect", {})

    def slack_disconnect(self) -> dict:
        """``{"disconnected": true, ...}``: the connection and every channel link removed."""
        return self._call("DELETE", "/slack")

    def slack_link_channel(self, conv: str, slack_channel: str) -> dict:
        """``{"conversation": Conv}``, the channel linked to the Slack channel ``slack_channel`` (its id)."""
        return self._call("PUT", f"/conversations/{conv}/slack", {"slack_channel": slack_channel})

    def slack_unlink_channel(self, conv: str) -> dict:
        return self._call("DELETE", f"/conversations/{conv}/slack")

    def slack_link_user(self) -> dict:
        """``{"url"}``: "Sign in with Slack" for the person's own Slack user."""
        return self._call("POST", "/slack/users/link", {})

    def slack_unlink_user(self) -> dict:
        return self._call("DELETE", "/slack/users/me")


# -- the delivery socket -----------------------------------------------------------------------------


# Both delivery modes acknowledge with ``connection_ack``. Its ``connectionTimeoutMs`` is the longest
# the socket may go without a frame. The server sends a ``ka`` frame every half of that.
ACK_WAIT = 10.0         # seconds to open the socket and hear connection_ack: the server's own auth deadline
QUIET_DEFAULT = 300.0   # seconds of silence allowed when an ack names no limit: AppSync Events' own
CLOSE_WAIT = 5.0        # seconds a close frame may take before the socket is dropped regardless


class DeliverySocket:
    """An open delivery socket and ``quiet``, the seconds it may go without a frame before it is taken
    as dead (the ack's ``connectionTimeoutMs``)."""

    def __init__(self, conn: live_docs.Connection, quiet: float) -> None:
        self._conn, self.quiet = conn, quiet

    @property
    def closed_code(self) -> int | None:
        return getattr(self._conn, "closed_code", None)

    @property
    def pongs(self) -> int | None:
        """How many of ``ping``'s the server has answered so far; None for a socket that can't ping."""
        return getattr(self._conn, "pongs", None)

    async def ping(self) -> None:
        await self._conn.ping()

    async def send(self, text: str) -> None:
        await self._conn.send(text)

    async def recv(self) -> str | None:
        return await self._conn.recv()

    async def close(self, code: int) -> None:
        await self._conn.close(code)


_APPSYNC_HOST = re.compile(
    r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.appsync-realtime-api\.[a-z0-9-]+\.amazonaws\.com"
)


def _appsync_authorization(host: str, base: str, token: str) -> dict[str, str]:
    if _APPSYNC_HOST.fullmatch(host):
        host = host.replace(".appsync-realtime-api.", ".appsync-api.", 1)
    elif host != urllib.parse.urlsplit(base).hostname:
        raise ChatError(400, "untrusted_delivery_host", "the AppSync delivery host is outside the API")
    return {"host": host, "Authorization": f"Bearer {token}"}


class AppSyncSocket(DeliverySocket):
    """Adapts AppSync Events subscriptions and event batches to the chat link's frames."""

    def __init__(self, conn: live_docs.Connection, quiet: float, host: str,
                 bearer: Callable[[], tuple[str, str]]) -> None:
        super().__init__(conn, quiet)
        self._host, self._bearer = host, bearer
        self._events: deque[str] = deque()
        # Keep an unsubscribe from passing its subscribe while the token is being read.
        self._sending = asyncio.Lock()

    async def send(self, text: str) -> None:
        frame = json.loads(text)
        async with self._sending:
            if frame.get("type") == "subscribe":
                try:
                    base, token = await asyncio.to_thread(self._bearer)
                except Exception:
                    # Left open, the socket would stay up without this conversation: closing it makes the
                    # link connect and subscribe again.
                    await _shut(self)
                    raise
                frame["authorization"] = _appsync_authorization(self._host, base, token)
                text = json.dumps(frame)
            # wsproto's error for a send after the close quotes the whole frame, token included.
            if self.closed_code is not None:
                raise ConnectionError("the AppSync delivery socket closed before the frame was sent")
            await super().send(text)

    async def recv(self) -> str | None:
        if self._events:
            return self._events.popleft()
        text = await super().recv()
        if text is None:
            return None
        try:
            frame = json.loads(text)
        except ValueError:
            return text
        if not isinstance(frame, dict) or frame.get("type") != "data":
            return text
        events = frame.get("event")
        if isinstance(events, str):
            events = [events]
        if isinstance(events, list):
            for event in events:
                if not isinstance(event, str):
                    continue
                try:
                    decoded = json.loads(event)
                except ValueError:
                    continue
                if isinstance(decoded, dict):
                    self._events.append(json.dumps({**frame, "event": decoded}))
        return self._events.popleft() if self._events else text


def _quiet(said: dict) -> float:
    ms = said.get("connectionTimeoutMs")
    if isinstance(ms, (int, float)) and not isinstance(ms, bool) and ms > 0:
        return ms / 1000
    return QUIET_DEFAULT


async def _shut(conn: Any) -> None:
    """Close a delivery socket however it stands: its close frame gets ``CLOSE_WAIT``, and a socket
    that is gone already or will not take one is dropped all the same."""
    try:
        async with asyncio.timeout(CLOSE_WAIT):
            await conn.close(live_docs.CLOSE_CLEAN)
    except Exception:  # noqa: BLE001 - closing is the last thing done with it
        log.debug("brindle: the delivery socket did not close cleanly", exc_info=True)


class ChatTransport:
    """Authenticates a local or AppSync delivery socket and waits for ``connection_ack``.

    Opening, the upgrade and the ack together take at most ``ACK_WAIT``."""

    def __init__(self, bearer: Callable[[], tuple[str, str]] = live_docs._bearer,
                 device: Callable[[], str] = chat_cache.device_id) -> None:
        self._bearer, self._device = bearer, device

    async def connect(self, url: str, *, delivery: dict | None = None) -> DeliverySocket:
        from brindle import airgap
        from brindle.pro import auth

        mode = "local" if delivery is None else delivery.get("mode")
        if mode not in ("local", "appsync"):
            raise ChatError(400, "unsupported_delivery_mode", "the bootstrap gave an unsupported chat delivery mode")
        auth.check_url(url.replace("ws://", "http://", 1).replace("wss://", "https://", 1))
        airgap.guard(url, "Team chat")
        parts = urllib.parse.urlsplit(url)
        if mode == "appsync" and parts.scheme != "wss":
            raise ChatError(400, "insecure_delivery_url", "AppSync chat delivery requires wss")
        base, token = await asyncio.to_thread(self._bearer)
        authorization = _appsync_authorization(parts.hostname or "", base, token) if mode == "appsync" else None
        opened: list[asyncio.StreamWriter] = []
        try:
            async with asyncio.timeout(ACK_WAIT):
                return await self._open(parts, token, opened, authorization)
        except BaseException as e:
            for writer in opened:
                writer.close()
            if isinstance(e, TimeoutError):
                raise ChatError(504, "connection_ack_timeout", "the delivery socket did not acknowledge") from None
            raise

    async def _open(self, parts: urllib.parse.SplitResult, token: str, opened: list[asyncio.StreamWriter],
                    authorization: dict[str, str] | None) -> DeliverySocket:
        secure = parts.scheme in ("https", "wss")
        context = None
        if secure:
            import ssl

            context = ssl.create_default_context()
            context.minimum_version = ssl.TLSVersion.TLSv1_2
        reader, writer = await asyncio.open_connection(parts.hostname, parts.port or (443 if secure else 80),
                                                       ssl=context)
        opened.append(writer)
        if authorization is None:
            conn = await live_docs.WsConnection.open(reader, writer, parts.netloc, parts.path, "")
            await conn.send(json.dumps({"type": "auth", "token": token}))
        else:
            conn = await self._appsync_upgrade(parts, reader, writer, authorization)
            await conn.send('{"type":"connection_init"}')
        text = await conn.recv()
        if text is None:
            raise ConnectionError("the chat delivery socket closed before acknowledging")
        try:
            said = json.loads(text)
        except ValueError:
            said = None
        if not isinstance(said, dict):
            raise ConnectionError("the chat delivery socket sent an invalid acknowledgement")
        kind = said.get("type")
        if kind != "connection_ack":
            await conn.close(live_docs.CLOSE_CLEAN)
            code = "refused"
            if authorization is None and isinstance(kind, str) and kind and (not token or token not in kind):
                code = kind
            raise ChatError(401, code, "the delivery socket refused the token")
        if authorization is not None:
            return AppSyncSocket(conn, _quiet(said), parts.hostname or "", self._bearer)
        return DeliverySocket(conn, _quiet(said))

    async def _appsync_upgrade(self, parts: urllib.parse.SplitResult, reader: asyncio.StreamReader,
                               writer: asyncio.StreamWriter, authorization: dict[str, str]) -> live_docs.WsConnection:
        from wsproto.utilities import ProtocolError

        device = await asyncio.to_thread(self._device)
        encoded = base64.urlsafe_b64encode(json.dumps(authorization).encode()).decode().rstrip("=")
        try:
            return await live_docs.WsConnection.open(
                reader, writer, parts.netloc, parts.path, "",
                subprotocols=["aws-appsync-event-ws", f"header-{encoded}"],
                extra_headers=((b"x-brindle-device-id", device.encode()),),
            )
        except (ProtocolError, UnicodeError):
            # The upgrade parser can include the server's selected subprotocol in its error.
            pass
        raise ConnectionError("the AppSync WebSocket upgrade was invalid")


# -- the link ---------------------------------------------------------------------------------------


OFF = ("chat_off", "entitlement_required")     # the bootstrap's answers that mean Team chat is off here
NOT_FOUND = "not_found"     # the server's own error code with a 404: any other 404 may be a gateway's
REFUSED_CLOSE = (4429,)     # the delivery socket's close code for too many connections: not a drop
RECHECK = 300.0             # seconds before a refused, switched-off or signed-out link checks again
AT_ONCE = 4                 # conversations catching up at once (section 5.3), and subscribes awaiting an answer
DAY = 86400.0               # the retention sweep runs at start and once a day
UPLOAD_EVERY = 10.0         # seconds between the session uploader's passes (s2; renewals are every 60)
PRESENCE_EVERY = 60.0       # seconds between presence heartbeats; the server forgets a person after 180
PRESENCE_FRESH = 120.0      # a heartbeat goes out only for use of brindle younger than this
_REMOVED = object()         # a fetched page says the person left the conversation
SIGNIN = "signin"           # chat_person: the sign-in generation the cache was read under (signin_key)
# A delivery socket only ever delivers, so one that died without closing looks like a quiet one. The
# link asks it for proof (``ChatLink._pulse``) instead of waiting out the ack's whole limit.
PING_EVERY = 15.0           # seconds a socket may show no life before the link pings it
PONG_WAIT = 10.0            # seconds a ping may go unanswered on a socket that has answered one before
LAST_LOOK = 1.0             # one more listen before such a socket is left: a busy machine may not have read its answer
LOOK_EVERY = 5.0            # an open socket is judged at least this often, so a suspended machine is seen soon after it wakes
SUSPENDED = 15.0            # the wall clock this far ahead of the loop's since the last look: the machine was suspended
NUDGE_EVERY = 5.0           # the person acting cuts a reconnect wait short at most this often
NUDGE_SPREAD = 1.0          # the wait is cut to a random part of this: a team coming back does not arrive as one


class _Gone(Exception):
    """The delivery socket is taken as dead: the link connects again."""


class Pulse:
    """What one delivery socket has shown of being alive, for ``ChatLink._pulse`` to judge."""

    def __init__(self, now: float, pongs: int | None) -> None:
        self.heard = now                    # when a frame was last read (at first: when it was set up)
        self.alive = now - PING_EVERY       # when it last showed life (a frame or a pong): the first ping goes at once
        self.ka = now                       # when its last ``ka`` was read (at first: when it was set up)
        self.kas = 0                        # how many ``ka`` frames it has sent
        self.pinged: float | None = None    # when the last ping went out, while it is unanswered
        self.asked: float | None = None     # when the last ping went out, answered or not
        self.first_ping: float | None = None    # when its first ping went out
        self.pongs = pongs                  # its count of pongs at the last look; None: it cannot ping
        self.answers = False                # it has answered a ping: only then is a missing answer its death
        self.looked = False                 # the last look before leaving it was taken

    def frame(self, now: float) -> None:
        self.heard = self.alive = now
        self.pinged, self.looked = None, False


def signin_key(signin: str | None) -> str | None:
    """What the cache keeps of a sign-in generation: a digest, never the marker itself."""
    import hashlib

    return None if signin is None else hashlib.sha256(signin.encode()).hexdigest()


class ChatLink:
    """One per daemon and account (section 5.3), started by ``start_chat_link`` in
    ``daemon/lifecycle.py`` beside the live docs manager.

    Every cache read and write runs in order on one database thread of the link's own, so a fetched
    page and a removal never interleave; every server call runs in a worker thread. A page asked for
    before the conversation was removed (its epoch has moved on) is discarded, and an event at or
    below ``have`` is skipped, so a late or repeated answer never overwrites newer state."""

    def __init__(self, api: ChatApi, transport: Any, *, db_factory: Callable[[], DB] = DB,
                 clock: Callable[[], float] = time.time,
                 wait: Callable[[float], Awaitable[None]] = live_docs._elapse, upload: bool = False,
                 retain_wait: Callable[[float], Awaitable[None]] = live_docs._elapse) -> None:
        self.api, self.transport = api, transport
        self._retain_wait = retain_wait     # the daily retention sweep's own clock, apart from the reconnect backoff
        self._upload = upload           # s2: run the session uploader (the daemon's link; a test's needn't)
        self.org = api.org
        self._expected_sub: str | None = None
        self._db_factory, self._clock, self._wait = db_factory, clock, wait
        self._cache: DB | None = None
        self._directory: dict[tuple, tuple[float, Future]] = {}
        self._directory_lock = threading.Lock()
        self._pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="brindle-chat-cache")
        self._conn: live_docs.Connection | None = None
        self._subs: dict[str, str] = {}             # subscription id -> conversation ("" for the person)
        self._numbered = 0
        self.subscribed: set[str] = set()           # conversations the socket confirmed
        self._joining: set[str] = set()             # joined while connected: read once when the socket confirms
        self._refused: dict[str, int] = {}          # conversation -> times this connection's server refused it
        self._to_subscribe: dict[str, str] = {}     # conversation -> channel, waiting for a place, in order
        self._asked: dict[str, bool] = {}           # conversations' unanswered subscriptions -> a keepalive came since
        self._rechecks: dict[str, asyncio.Task] = {}    # the one settings read for a burst of refusals
        self._rechecks_again: set[str] = set()      # another refusal came while that read was in flight
        self.members: set[str] = set()              # conversations the person is in, as the last bootstrap said
        self.created: set[str] = set()              # locally created or joined before their first member event
        self._gen = 0                               # moves on when the whole cache is deleted
        self._bootstrap_started = 0
        self._bootstrap_accepted = 0
        self._bootstrap_lock = asyncio.Lock()
        self._confirming: asyncio.Task | None = None    # ``confirm``'s bootstrap, shared by who asks meanwhile
        self._epoch: dict[str, int] = {}            # moves on when one conversation's cache is deleted
        self.failed_threads: dict[str, set[tuple[str, int]]] = {}  # conversation -> (account, root)
        self._catching: dict[str, asyncio.Task] = {}
        self._again: set[str] = set()                # conversations whose head rose during a catch-up
        self._serials: dict[str, tuple[Any, asyncio.Lock]] = {}     # one page applied and reread at a time
        self._gate: tuple[Any, asyncio.Semaphore] | None = None
        self._person: asyncio.Task | None = None
        self._retention: asyncio.Task | None = None
        self._disk_monitor: asyncio.Task | None = None
        self._disk_changed = asyncio.Event()
        self._recheck_kicked = asyncio.Event()
        self.disk_epoch = object()  # a refusal invalidates concurrent reads, never remember an allow
        self._person_again = False
        self._tasks: set[asyncio.Task] = set()
        self._outbound: dict[str, asyncio.Task] = {}  # conversation -> its one delivery in flight
        self._outbound_again: set[str] = set()      # conversations woken while their delivery was in flight
        # A send that failed for the moment on a live socket (``_await_proof``):
        self._failing: set[str] = set()             # conversations whose last send stopped on that
        self._stalled: set[str] = set()             # those of them whose rows wait for the socket to show life
        self._ask_owed = False                      # the socket is still to be pinged for these failures
        self._proved_at: float | None = None        # when a sign of life last started such rows again
        self._plan_syncs: dict[str, asyncio.Task] = {}
        self._plans_again: set[str] = set()
        self._session_out: dict[str, asyncio.Task] = {}     # session root -> its one delivery in flight
        self._session_again: set[str] = set()       # roots woken while their delivery was in flight
        self._missed: dict[str, asyncio.Task] = {}  # the read after AppSync failed to deliver an event
        self._missed_again: set[str] = set()        # conversations with another such failure meanwhile
        self._inbox_reads: dict[str, asyncio.Task] = {}     # the one Inbox feed read in flight
        self._inbox_again: set[str] = set()         # asked for again while it was in flight
        self._inbox_asked = 0                       # the generation the latest request was made in
        # Held by the read while it keeps and publishes its answer; a switch-off waits it out.
        self._inbox_fence = threading.Lock()
        self._ended: asyncio.Event | None = None    # set when this connection ends: a busy wait stops there
        self._task: asyncio.Task | None = None
        self._loop: asyncio.AbstractEventLoop | None = None     # the loop ``run`` runs on, for ``wake``
        self._stopping = False
        self._retained_at: float | None = None
        self._retained_days: Any = None             # the policy that sweep used
        self._delivery: dict = {}
        self.me: dict = {}
        self.person_at: float | None = None         # when the app last said the person was using it
        self._presence: asyncio.Task | None = None  # the heartbeat loop, while the server offers it
        self._presence_offered = False              # by the last bootstrap accepted
        self._beat_due = 0.0                        # no heartbeat before this, whatever the connection
        self.off: str | None = None                 # the bootstrap's code while Team chat is off
        self.unavailable = False                    # the server has no Team chat (a 404): not off
        self.photos: dict[tuple[str, str | int], str] = {}  # (subject, version), under cache_lock
        self.photo_delivery = threading.Lock()
        self._up = False                            # connected and subscribed
        self._doubt = False                         # the socket has gone unusually quiet: not known dead yet
        self._beat: Pulse | None = None             # the open socket's signs of life
        self._listening: asyncio.Timeout | None = None  # the wait on the socket's next frame, to cut it short
        self._clocks: tuple[float, float] | None = None     # the wall clock and the loop's at the last look
        self._ka_gaps: deque[float] = deque(maxlen=5)   # the last times between two ``ka`` frames of one socket
        self._gap_drops = 0                         # sockets in a row left for a late ``ka`` and nothing surer
        self._ponged = False                        # a socket of this link has answered a ping
        self._ping_closes = 0                       # sockets in a row the server closed right after their first ping
        self._pings_off = False                     # this server hangs up on a ping: no socket of it is pinged
        self._nudged = asyncio.Event()              # the person acted while the link waits to connect again
        self._nudged_at: float | None = None        # when a wait was last cut short for that
        self._resting = False                       # in that wait now
        self._connected = False                     # connected since the last backoff
        self._dropped = False                       # this link closed the connection: the backoff keeps growing
        self.calls = 0                              # server calls in flight
        self.stats = {"thin": 0, "fetches": 0, "applied": 0, "person": 0}
        from brindle.pro import session_log

        self.uploader = session_log.Uploader(db_factory)    # s2: the local sessions' status and log

    @property
    def live(self) -> bool:
        """What the app is told: connected, subscribed and not in doubt. While the socket has gone quiet
        past its usual rhythm the link works on (sends, catch-ups) but no longer says it is current."""
        return self._up and not self._doubt

    @live.setter
    def live(self, up: bool) -> None:
        self._up, self._doubt = up, False

    @property
    def expected_sub(self) -> str | None:
        """The subject this link is for, pinned by AccountLink before the first bootstrap. The server
        api is pinned to it too, so no call of this link goes out with another account's credentials."""
        return self._expected_sub

    @expected_sub.setter
    def expected_sub(self, sub: str | None) -> None:
        self._expected_sub = sub
        if isinstance(self.api, ChatApi):
            self.api.pinned_sub = sub

    async def _db(self, fn: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:
        """``fn(db, *args, **kwargs)`` on the link's database thread."""
        return await asyncio.wrap_future(self._submit_db(fn, *args, **kwargs))

    def _submit_db(self, fn: Callable[..., Any], *args: Any, **kwargs: Any) -> Future:
        def call() -> Any:
            if self._cache is None:
                self._cache = self._db_factory()
            return fn(self._cache, *args, **kwargs)

        return self._pool.submit(call)

    async def _server(self, fn: Callable[..., Any], *args: Any) -> Any:
        """A blocking server call, in a worker thread under the client's own limit (section 5.1)."""
        self.calls += 1
        try:
            return await asyncio.to_thread(fn, *args)
        finally:
            self.calls -= 1

    def forget_directory(self) -> None:
        with self._directory_lock:
            self._directory.clear()

    def flush_photo(self, db: DB) -> str | None:
        """Send an explicitly queued edit and return its delivery warning, if any."""
        from brindle.pro import auth

        def owner() -> dict:
            me = chat_cache.person(db, self.org, "me") or {}
            if (self._stopping or active() is not self or self.off or self._gen != generation
                    or not self.expected_sub or me.get("sub") != self.expected_sub):
                return {}
            return me

        with self.photo_delivery:
            with cache_lock:
                generation = self._gen
                me = owner()
                queued = chat_cache.person(db, self.org, "photo_pending")
                if not me:
                    return "team_unshared"
                if not queued or queued["sub"] != me.get("sub"):
                    return None
                photo_version = me.get("photo")
            status = None
            try:
                got = self.api.set_photo(queued["image"])
            except ChatError as e:
                # Servers without photo routes can't share this account's edit.
                if e.status in (400, 404, 405, 413, 415, 422, 501):
                    status = "team_unshared"
                else:
                    return "team_pending"
                got = None
            except (auth.AuthError, OSError):
                return "team_pending"
            if got is not None and "photo" not in got:
                return "team_pending"
            with cache_lock:
                me = owner()
                if not me:
                    return "team_unshared"
                pending = chat_cache.person(db, self.org, "photo_pending")
                if pending != queued:
                    return "team_pending" if pending else None
                chat_cache.finish_photo(db, self.org, {**me, "photo": got["photo"]} if got is not None else None,
                                        refused={"sub": me["sub"], "image": queued["image"],
                                                 "photo_version": photo_version}
                                        if status == "team_unshared" and me.get("photo") == photo_version else None)
                self._publish(db, "state")
            return status

    def _flush_photo(self) -> None:
        db = self._db_factory()
        try:
            self.flush_photo(db)
        finally:
            if self._db_factory is DB:
                db.conn.close()

    def directory(self, sub: str, conv: str | None, kind: str) -> dict:
        """Share short-lived unfiltered directory reads across the open channel's screens."""
        key = (sub, conv, kind)
        with self._directory_lock:
            now = time.monotonic()
            self._directory = {k: entry for k, entry in self._directory.items()
                               if not entry[1].done() or now - entry[0] < DIRECTORY_KEPT_SECONDS}
            pending = self._directory.get(key)
            if pending is None:
                answer: Future = Future()
                self._directory[key] = (now, answer)
        if pending is not None:
            return pending[1].result()
        try:
            got = self.api.members(conv) if kind == "members" else self.api.people("", conv)
        except BaseException as e:
            with self._directory_lock:
                if self._directory.get(key) == (now, answer):
                    del self._directory[key]
                answer.set_exception(e)
            raise
        answer.set_result(got)
        return got

    def _publish(self, db: DB, what: str, **fields: Any) -> None:
        """One thin ``chat.changed`` bus event (section 5.7): what changed, never its text."""
        from brindle import bus

        if what in ("state", "conv", "work"):
            self.forget_directory()
        bus.publish(db, "chat.changed", org=self.org, what=what, **{k: v for k, v in fields.items() if v is not None})

    def _spawn(self, coro: Awaitable[Any]) -> asyncio.Task:
        task = asyncio.get_running_loop().create_task(self._quietly(coro))
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        return task

    @staticmethod
    async def _quietly(coro: Awaitable[Any]) -> None:
        try:
            await coro
        except Exception:  # noqa: BLE001 - the next connect reads everything again
            log.debug("brindle: a chat link step failed", exc_info=True)

    # f3: the reconnecting loop and what it reads after each connect
    def start(self) -> None:
        self._task = asyncio.get_running_loop().create_task(self.run())
        self._disk_monitor = asyncio.get_running_loop().create_task(self._monitor_disk_access())

    def disk_access(self, org: str, sub: str) -> frozenset[str] | None:
        """Resolve this member's effective policy afresh, even at an unchanged settings version: the
        conversations their agents may read now (DMs included), or None when they may read none or it
        can't be told."""
        try:
            policy = self.api.settings()
            decision, convs = policy.get("agent_disk_access"), policy.get("agent_disk_conversation_ids")
            if (type(policy.get("version")) is int and policy.get("available") is True
                    and policy["settings"].get("team_chat") is True
                    and decision.get("allowed") is True and decision.get("org_id") == org == self.org
                    and decision.get("sub") == sub
                    and isinstance(convs, list) and all(isinstance(c, str) for c in convs)):
                return frozenset(convs)
        except Exception:
            # A failed or malformed settings response must not take ordinary chat offline.
            pass
        self.disk_epoch = object()
        return None

    async def _monitor_disk_access(self) -> None:
        while not self._stopping and self.expected_sub:
            self._disk_changed.clear()
            await asyncio.to_thread(self.disk_access, self.org, self.expected_sub)
            try:
                await asyncio.wait_for(self._disk_changed.wait(), RECHECK)
            except TimeoutError:
                pass

    def wake(self, conv: str) -> None:
        """From any thread (a local route that just queued a row): send the conversation's waiting
        outbox rows now, on the link's loop. Nothing happens while the link is not running; its next
        connect sends them."""
        loop = self._loop
        if loop is None or self._stopping or loop.is_closed():
            return
        try:
            loop.call_soon_threadsafe(self._kick_outbox, conv)
            if conv != "library":       # a person's own send, not the Library's housekeeping
                loop.call_soon_threadsafe(self._nudge)
        except RuntimeError:      # the loop closed meanwhile
            pass

    def _nudge(self) -> None:
        """On the link's loop: the person just did something that needs the server. A wait before the
        next connection attempt is cut short, and rows that wait since a send failed for the moment on
        a socket that is up go again, either at most once every ``NUDGE_EVERY`` seconds; and a socket
        that sat through a suspended machine is looked at now, not at its next ping."""
        now = asyncio.get_running_loop().time()
        if (self._resting or self._stalled) and (self._nudged_at is None or now - self._nudged_at >= NUDGE_EVERY):
            self._nudged_at = now
            if self._resting:
                self._nudged.set()
            self._start_stalled()
        if self._clock_jumped():
            self._look_now()

    def _clock_jumped(self) -> bool:
        """Whether the wall clock ran ``SUSPENDED`` seconds further than the loop's since the socket was
        last looked at: the loop's clock stands still while the machine is suspended, and by then the
        socket's other end has usually given it up without a word reaching here."""
        before = self._clocks
        return (before is not None and
                (self._clock() - before[0]) - (asyncio.get_running_loop().time() - before[1]) > SUSPENDED)

    def _look_now(self) -> None:
        """On the link's loop: end the current wait for a frame, so ``_pulse`` judges the socket now."""
        listening = self._listening
        if listening is not None:
            try:
                listening.reschedule(asyncio.get_running_loop().time())
            except RuntimeError:    # it ended by itself this very moment
                pass

    def reread_soon(self, conv: str) -> None:
        """From any thread (a thread page applied by a route): read the conversation's owed edits again
        now, on the link's loop, through a catch-up. Nothing happens while the link is not running; its
        next catch-up reads them."""
        loop = self._loop
        if loop is None or self._stopping or loop.is_closed():
            return
        try:
            loop.call_soon_threadsafe(self._kick, conv)
        except RuntimeError:      # the loop closed meanwhile
            pass

    def revoke(self, conv: str, live: Callable[[], bool]) -> None:
        """``drop`` for a server refusal on a route worker, which waits for it. Membership ends and the cache
        goes in one step on the database thread, where every fetched page is applied: none can follow it."""
        def forget(db: DB) -> bool:
            if active() is not self or not live():
                return False
            self._moved_on(conv)
            self._forget(db, conv)
            return True

        async def unsubscribe() -> None:
            if conv not in self.members:        # joined again meanwhile: the subscription is that membership's
                await self._unsubscribe(self._conn, self._detach(conv))

        try:
            removing = self._submit_db(forget)
        except RuntimeError:      # the link stopped meanwhile
            return
        loop = self._loop
        if not removing.result() or loop is None or self._stopping or loop.is_closed():
            return
        try:
            loop.call_soon_threadsafe(lambda: self._spawn(unsubscribe()))
        except RuntimeError:      # the loop closed meanwhile
            pass

    async def run(self) -> None:
        """Connect, live, drop, wait, connect again. A refusal the server names is not a drop: the link
        waits ``RECHECK`` and checks again, and never gives up until the daemon stops."""
        self._loop = asyncio.get_running_loop()
        # Not in ``_tasks``: a connection's end waits for those, and this one outlives every connection.
        self._retention = self._loop.create_task(self._retain_daily())
        failures = 0
        while not self._stopping:
            # Keep a wake received during this bootstrap until we know whether it was refused.
            self._recheck_kicked.clear()
            refused = False
            try:
                refused = await self.resume() in REFUSED_CLOSE
            except ChatError as e:
                if e.code in OFF:
                    await self.switched_off(e.code)
                    refused = True
                elif self._no_chat_here(e):
                    # A server that doesn't serve Team chat (yet): not available here, which is not off,
                    # so nothing is deleted. It is checked again after RECHECK, not on the short backoff.
                    log.debug("brindle: this server has no Team chat: %s", e)
                    refused = True
                else:
                    log.debug("brindle: the chat server refused the link: %s", e)
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001 - unknown is not off: nothing is deleted, the link tries again
                log.debug("brindle: the chat link dropped", exc_info=True)
            if self._stopping:
                return
            if refused or self.off is not None:     # switched off while it was live: as off at connect
                failures = 0
                await self._wait_refused()
                continue
            if self._connected:     # it was live: the backoff starts again, unless the link closed it
                if not self._dropped:
                    failures = 0
                self._connected = False
            self._dropped = False
            self._nudged.clear()
            self._resting = True
            try:
                if await self._wait_unless(live_docs.BACKOFF[min(failures, len(live_docs.BACKOFF) - 1)], self._nudged):
                    # The person is waiting on it. Now, give or take: a whole team coming back to a
                    # server that just recovered doesn't arrive in the same instant.
                    await self._wait(NUDGE_SPREAD * random.random())
            finally:
                self._resting = False
            failures += 1

    def _no_chat_here(self, e: ChatError) -> bool:
        """Whether a refused bootstrap says this server has no Team chat: only a 404 in the server's own
        words (``NOT_FOUND``) does. Any other (no error code, or one that is not the server's) may be a
        gateway's, while the server is updated or away, however long that lasts: it passes like any
        fault, on the short backoff, and is never said to be a server without Team chat."""
        return e.status == 404 and e.code == NOT_FOUND

    async def _wait_refused(self) -> None:
        await self._wait_unless(RECHECK, self._recheck_kicked)

    async def _wait_unless(self, seconds: float, cut: asyncio.Event) -> bool:
        """``seconds`` on the link's clock, or until ``cut`` is set. Whether it was cut short."""
        timer = asyncio.ensure_future(self._wait(seconds))
        woken = asyncio.create_task(cut.wait())
        waiting = {timer, woken}
        try:
            done, _ = await asyncio.wait(waiting, return_when=asyncio.FIRST_COMPLETED)
            if timer in done:
                timer.result()
                return False
            return True
        finally:
            for task in waiting:
                task.cancel()
            await asyncio.gather(*waiting, return_exceptions=True)

    async def resume(self) -> int | None:
        """One connection's life: the bootstrap (removals first), the socket and its subscriptions, a
        catch-up for each conversation behind its head, the person log and the outbox; then thin events
        until the socket closes or goes quiet for longer than its ack allows. Returns the socket's close
        code. The socket is closed however this ends; the reconnect backoff starts again only once the
        server took the set-up (a confirmed subscription, an event or a ``ka``), so a connection whose
        set-up fails or is refused keeps the backoff growing (``handle``)."""
        await self.refresh()
        delivery = self._delivery
        conn = await self.transport.connect(self._address(delivery), delivery=delivery)
        self._conn = conn
        self._dropped = False      # the previous socket may have ended while chat was switched off
        ended = self._ended = asyncio.Event()
        try:
            if self.me.get("sub"):
                await self._subscribe("", person_channel(self.org, str(self.me["sub"])))
            rows = await self._db(chat_cache.convs, self.org)
            for row in rows:
                if row["conv"] in self.members:
                    # A message posted before the subscription is confirmed sends no thin event here, even
                    # when ``have`` equals the bootstrap's head: the confirmation reads once from ``have``.
                    self._joining.add(row["conv"])
                    await self._subscribe(row["conv"], channel(self.org, row["conv"]))
            self.live = True
            await self._db(self._publish, "state")
            for row in rows:        # the newest event first: the others wait their turn in that order
                if row["conv"] in self.members and int(row["head"]) > int(row["have"]):
                    self._kick(row["conv"])
            await self.read_person_log()
            await self.drain_outbox(wait=False)     # a conversation waiting out chat_busy holds up no event
            if self._upload:
                self._spawn(self.upload_sessions())
            self._follow_presence()
            quiet = getattr(conn, "quiet", None)
            loop = asyncio.get_running_loop()
            beat = None
            if quiet is not None:       # a real socket: one that died without a word looks like a quiet one
                beat = self._beat = Pulse(loop.time(), getattr(conn, "pongs", None))
                self._clocks = (self._clock(), loop.time())
            while True:
                listening = None
                try:
                    until = None if beat is None else await self._pulse(conn, beat, quiet)
                    async with asyncio.timeout_at(until) as listening:
                        self._listening = listening
                        text = await conn.recv()
                except _Gone as gone:
                    log.debug("brindle: the delivery socket %s: connecting again", gone)
                    return None
                except TimeoutError:
                    if beat is None or listening is None or not listening.expired():
                        return None
                    continue        # ``_pulse`` says what this much silence means
                finally:
                    self._listening = None
                if text is None:
                    if beat is not None:
                        self._closed_on_ping(conn, beat, loop.time())
                    return getattr(conn, "closed_code", None)
                if beat is not None:
                    beat.frame(loop.time())
                    if self._doubt:
                        self._doubt = False
                        await self._db(self._publish, "state")
                self._proved()
                await self.handle(text)
        finally:
            was_live = self._up
            self._conn, self.live = None, False
            self._beat = self._clocks = None
            ended.set()                 # a delivery waiting out chat_busy stops: the next connect sends it
            self._stalled.clear()       # and so do rows waiting on this socket's proof
            self._failing.clear()
            self._ask_owed = False
            self._subs.clear()
            self.subscribed.clear()
            self._joining.clear()
            self._to_subscribe.clear()
            self._asked.clear()
            self._refused.clear()       # the next connection subscribes to them again
            await _shut(conn)
            if was_live and not self._stopping:     # else an open conversation goes on looking current
                await self._quietly(self._db(self._publish, "state"))
            # Not the Inbox read: it needs no socket, so it holds up no reconnect, and ``stop`` waits for it.
            pending = [t for t in (*self._catching.values(), self._person, *self._tasks)
                       if t and not t.done() and t not in self._inbox_reads.values()]
            await asyncio.gather(*pending, return_exceptions=True)

    async def _pulse(self, conn: Any, beat: Pulse, quiet: float) -> float:
        """Judge the open socket by what it has shown, and say when (on the loop's clock) to look again
        unless a frame comes first. ``_Gone`` when it is taken as dead.

        The ack's ``quiet`` only bounds the silence loosely (five minutes on AppSync, which promises a
        ``ka`` a minute), so a socket that has shown no life for ``PING_EVERY`` seconds is pinged. An
        answer that doesn't come within ``PONG_WAIT`` is its death only if it has answered a ping before:
        AWS documents the ``ka`` and says nothing of pings. One that never answered is judged by the
        usual time between its ``ka`` frames, two of them missed, and more with every socket in a row
        that was left for that alone, so a healthy one that is only quiet is not dropped again and again.
        A ping is a write besides, and a write on a path that is gone often fails at once."""
        now = asyncio.get_running_loop().time()
        if self._clock_jumped():
            raise _Gone("sat through a suspended machine")
        self._clocks = (self._clock(), now)
        pongs = getattr(conn, "pongs", None)
        if pongs is not None and pongs != beat.pongs:
            beat.pongs = pongs
            if beat.asked is not None:
                # Alive when it was asked, at least. Not now: the answer may have been read long before
                # this look, behind the frames that followed the ping.
                beat.alive = max(beat.alive, beat.asked)
                beat.answers, beat.pinged, beat.looked = True, None, False
                self._gap_drops, self._ponged = 0, True
                self._proved(answer=True)
        if beat.first_ping is not None and now >= beat.first_ping + PONG_WAIT / 2:
            self._ping_closes = 0       # it took a ping and is still here
        can_ping = beat.pongs is not None and not self._pings_off
        # A socket that answers is judged by the ping that is out, however late this look comes: it is
        # not asked again first, which would move the limit on with every late look. One that never
        # answered is asked on, for the write.
        ping_at = None
        if can_ping and beat.pinged is None:
            ping_at = beat.alive + PING_EVERY
        elif can_ping and not beat.answers:
            ping_at = beat.pinged + PING_EVERY
        if ping_at is not None and now >= ping_at:
            await conn.ping()
            beat.pinged = beat.asked = now
            ping_at = None if beat.answers else now + PING_EVERY
            if beat.first_ping is None:
                beat.first_ping = now
        gone_at, doubt_at, why = beat.heard + quiet, None, ""
        if beat.answers:
            if beat.pinged is not None:
                doubt_at = beat.pinged + PONG_WAIT / 2
                if beat.pinged + PONG_WAIT < gone_at:
                    gone_at, why = beat.pinged + PONG_WAIT, "left a ping unanswered"
        elif self._ka_gaps:
            usual = max(self._ka_gaps)
            doubt_at = beat.ka + 1.5 * usual
            if beat.ka + usual * (2.5 + self._gap_drops) < gone_at:
                gone_at, why = beat.ka + usual * (2.5 + self._gap_drops), "missed its keep-alives"
        if now >= gone_at:
            if not why:
                raise _Gone("was quiet past its limit")
            if beat.looked:
                if not beat.answers:
                    self._gap_drops += 1
                raise _Gone(why)
            # A busy machine may not have read what the socket holds yet: one short listen more.
            beat.looked = True
            gone_at = now + LAST_LOOK
        doubt = doubt_at is not None and now >= doubt_at
        if doubt != self._doubt:
            self._doubt = doubt
            await self._db(self._publish, "state")
        # Never longer than ``LOOK_EVERY`` without a look: the loop's clock stands still while the
        # machine is suspended, so what is left of this wait is all that passes after it wakes before
        # the wall clock's jump is seen, with nobody at the keyboard to say so sooner.
        looks = [gone_at, now + LOOK_EVERY]
        if doubt_at is not None and now < doubt_at:
            looks.append(doubt_at)
        if ping_at is not None:
            looks.append(ping_at)
        if can_ping and beat.pinged is not None and now < beat.pinged + PONG_WAIT / 2:
            looks.append(beat.pinged + PONG_WAIT / 2)       # an answer has come by then, if one will
        return min(looks)

    def _closed_on_ping(self, conn: Any, beat: Pulse, now: float) -> None:
        """The server closed the socket. Nothing says every server takes a ping kindly: when two sockets
        in a row are closed right after their first, and no socket of this link ever answered one, the
        link stops pinging and judges its sockets by their ``ka`` frames alone, as it would have to if
        no answer ever came."""
        if beat.asked is not None and getattr(conn, "pongs", None) != beat.pongs:
            self._ponged = True         # answered since the last look: this server takes pings
        if self._ponged or beat.first_ping is None or now >= beat.first_ping + PONG_WAIT / 2:
            return
        self._ping_closes += 1
        if self._ping_closes >= 2 and not self._pings_off:
            self._pings_off = True
            log.info("brindle: the chat server closes sockets that are pinged: not pinging it")

    def _heard_ka(self) -> None:
        beat = self._beat
        if beat is None:
            return
        now = asyncio.get_running_loop().time()
        if beat.kas:        # between two of one socket's: the first follows the set-up by any time at all
            self._ka_gaps.append(now - beat.ka)
            self._gap_drops = 0
        beat.ka, beat.kas = now, beat.kas + 1

    async def refresh(self) -> None:
        """Read the bootstrap: every conversation it no longer lists (or lists as ended) is deleted from
        the cache before anything is fetched for it, the rest are saved, and when the socket is up the
        new ones are subscribed to and caught up. Registers the device once per sign-in and key."""
        # A removal applied while the bootstrap is in flight is newer than it: the save and the members
        # below leave that conversation out.
        # Team chat switched off while it is in flight is newer than it too: its answer is dropped
        # whole, so a late "on" never brings back the cache the switch deleted.
        gen = self._gen
        self._bootstrap_started += 1
        request = self._bootstrap_started
        base = await self._db(chat_cache.bootstrap_base, self.org)
        epochs = dict(self._epoch)
        try:
            boot = await self._server(self.api.bootstrap)
        except ChatError as e:
            # Repeating a shutdown for an old refusal would invalidate a newer reactivation.
            if (self._gen != gen or request < self._bootstrap_accepted) and e.code in OFF:
                return
            # A server that doesn't serve Team chat (yet) is said, not left looking like a connect in
            # progress. The next bootstrap it answers clears it.
            if (self._no_chat_here(e) and not self.unavailable
                    and self._gen == gen and request >= self._bootstrap_accepted):
                self.unavailable = True
                await self._db(self._publish, "state")
            raise
        me = boot.get("me") if isinstance(boot.get("me"), dict) else {}
        if self.expected_sub and me.get("sub") != self.expected_sub:
            # Credentials changed before the account monitor could replace this link.
            raise ChatError(403, "account_changed")
        # A newer bootstrap may have retired removal markers that this one still needs.
        # Order the cache save and live membership update together, leaving server reads concurrent.
        async with self._bootstrap_lock:
            if self._gen != gen or request < self._bootstrap_accepted:
                return
            # The database thread can finish the save even if this caller is cancelled.
            self._bootstrap_accepted = request
            # Set before the save publishes `state`; a switch-off after this moves the generation.
            self.off = None
            self.unavailable = False
            self.me = me
            self._delivery = boot.get("delivery") if isinstance(boot.get("delivery"), dict) else {}
            features = boot.get("features")
            self._presence_offered = isinstance(features, list) and "presence" in features
            self._follow_presence()         # before the save: a beat coming due meanwhile follows this answer
            got = await self._db(self._save, boot, *base, gen)
            if got is None or self._gen != gen:
                return
            gone, saved = got
            members = {conv for conv in saved if self._epoch.get(conv, 0) == epochs.get(conv, 0)}
            for conv in (self.members | self.created.intersection(gone)) - members:
                self._moved_on(conv)
            self.members = members
            self.created.difference_update(members)
            conn = self._conn
            detached = [sub for conv in gone for sub in self._detach(conv)]
        await self._unsubscribe(conn, detached)
        await self._register_device(gen)
        await self._retain()
        if await self._db(chat_cache.person, self.org, "photo_pending"):
            await self._server(self._flush_photo)
        if self._conn is not None:
            for row in await self._db(chat_cache.convs, self.org):
                if self._gen != gen:
                    return
                conv = row["conv"]
                if conv not in self.members:
                    continue
                if conv not in self._subs.values() and conv not in self._refused:
                    self._joining.add(conv)
                    await self._subscribe(conv, channel(self.org, conv))
                # A refresh can reveal a missed event even on a confirmed subscription.
                if int(row["head"]) > int(row["have"]):
                    self._kick(conv)

    def _save(self, db: DB, boot: dict, read_at: int, versions: dict[str, int | None],
              receipts: dict[tuple[str, str], int], reads: dict[str, int],
              me_revision: int, gen: int) -> tuple[list[str], set[str]] | None:
        if self._gen != gen:
            # Switched off after it was read: ``switched_off`` moves the generation before it queues the
            # deletion on this thread, so a save that sees it unmoved is deleted by that deletion after it.
            return None
        gone, saved = chat_cache.save_bootstrap(db, self.org, boot, read_at=read_at, versions=versions,
                                               receipts=receipts, reads=reads, me_revision=me_revision)
        signin = signin_key(getattr(self.api, "pinned_signin", None))
        if signin is not None:
            # The sign-in this cache was read under: AccountLink reuses it (after a restart, or a switch that
            # failed part way) only for that very sign-in, never across a logout and return.
            chat_cache.set_person(db, self.org, SIGNIN, signin)
        if chat_cache.person(db, self.org, "on_since") is None:
            # s2: when chat came on here; a session started before it is private without a switch (5.11).
            chat_cache.set_person(db, self.org, "on_since", self._clock())
        if chat_cache.person(db, self.org, "cursor") is None:
            # A first start reads the person log from now: the bootstrap already says where it stands.
            chat_cache.set_person(db, self.org, "cursor", int(self.me.get("head") or 0))
        for conv in gone:
            self._conversation_removed(db, conv)
        self._publish(db, "state")
        return gone, saved

    async def switched_off(self, code: str) -> None:
        """Team chat is off here, or the plan lost it: the whole cache goes (section 5.15). Every
        conversation's subscription is let go with it; the person's own stays, as the server keeps it
        open for the `settings` event that switches chat on again."""
        # All before the first await: a refresh in flight sees the generation moved and stands down, and
        # one already subscribing finds no member left, so nothing joins after this snapshot.
        self.off = code
        self._follow_presence()
        self.members.clear()
        self.failed_threads.clear()
        self.created.clear()
        self._again.clear()
        self._refused.clear()       # switched on again on this connection: subscribed again
        self._gen += 1
        conn = self._conn
        detached = [sub for sub, conv in self._subs.items() if conv]
        for sub in detached:
            del self._subs[sub]
        self.subscribed.clear()
        self._joining.clear()
        self._to_subscribe.clear()
        self._asked.clear()

        def forget(db: DB) -> None:
            # An Inbox read that found itself wanted before ``_gen`` moved finishes publishing first:
            # waited out here, on the cache's thread, never on the event loop.
            with self._inbox_fence:
                pass
            _forget_org(db, self.org, self.expected_sub or self.me.get("sub"))
            self._publish(db, "state")

        await self._db(forget)
        await self._unsubscribe(conn, detached)

    async def _register_device(self, gen: int) -> None:
        sub = self.me.get("sub")
        if not sub:
            return

        def mark(db: DB, marker: str) -> None:
            if self._gen == gen:        # switched off meanwhile: the cache it would mark is gone
                chat_cache.set_person(db, self.org, "device_registered", marker)

        try:
            marker = f"{sub}:{await self._server(self.api.device_id)}"
            if await self._db(chat_cache.person, self.org, "device_registered") == marker:
                return
            await self._server(self.api.register_device)
            await self._db(mark, marker)
        except Exception:  # noqa: BLE001 - the next connect registers it
            log.debug("brindle: the chat device isn't registered yet", exc_info=True)

    async def _retain_daily(self) -> None:
        """Retention from the cached setting at start and once a day, whatever the network does: an
        offline restart or a quiet socket still sweeps what has expired (section 5.15)."""
        while not self._stopping:
            try:
                await self._retain(due=True)
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001 - the next day's sweep tries again
                log.debug("brindle: the chat retention sweep failed", exc_info=True)
            await self._retain_wait(DAY)

    async def _retain(self, *, due: bool = False) -> None:
        """The organization's retention, with no server call. ``due`` (the daily timer) always sweeps; the
        other callers sweep only if a day has passed or a bootstrap changed the policy the last sweep used."""
        now = self._clock()
        days = await self._db(chat_cache.person, self.org, "retention_days")
        if (not due and self._retained_at is not None and now - self._retained_at < DAY
                and days == self._retained_days):
            return

        def sweep(db: DB) -> None:
            from brindle import inbox_team

            before = chat_cache.retention_cutoff(days, now)
            if before is not None:
                sub = self.expected_sub or self.me.get("sub") or (chat_cache.person(db, self.org, "me") or {}).get("sub")
                if sub:
                    inbox_team.expire_messages(db, sub, self.org, before)
            if chat_cache.apply_retention(db, self.org, days, now):
                self._publish(db, "message")

        await self._db(sweep)
        self._retained_at, self._retained_days = now, days      # only a sweep that finished counts

    def _address(self, delivery: dict) -> str:
        """The delivery socket's address: the bootstrap's, made absolute on the server's own host."""
        url = str(delivery.get("url") or "")
        if "://" not in url:
            parts = urllib.parse.urlsplit(self.api.base())
            url = f"{parts.scheme}://{parts.netloc}{url}"
        return url.replace("https://", "wss://", 1).replace("http://", "ws://", 1)

    async def _subscribe(self, conv: str, path: str) -> None:
        """Ask for ``conv``'s events once. A person can be in many conversations, and the server checks
        each one: only ``AT_ONCE`` wait for its answer, the rest for a place. The person's own goes at once."""
        if self._conn is None or conv in self._subs.values():
            return
        if conv:
            self._to_subscribe.setdefault(conv, path)
            await self._subscribe_next()
        else:
            await self._ask(conv, path)

    async def _subscribe_next(self) -> None:
        while self._conn is not None and self._to_subscribe and len(self._asked) < AT_ONCE:
            conv = next(iter(self._to_subscribe))
            await self._ask(conv, self._to_subscribe.pop(conv))

    async def _ask(self, conv: str, path: str) -> None:
        self._numbered += 1
        sub = f"s{self._numbered}"
        self._subs[sub] = conv
        if conv:
            self._asked[sub] = False
        try:
            await self._conn.send(json.dumps({"type": "subscribe", "id": sub, "channel": path}))
        except BaseException:
            self._subs.pop(sub, None)
            self._asked.pop(sub, None)
            raise

    def _detach(self, conv: str) -> list[str]:
        self.subscribed.discard(conv)
        self._joining.discard(conv)
        self._to_subscribe.pop(conv, None)
        detached = [s for s, c in self._subs.items() if c == conv]
        for sub in detached:
            del self._subs[sub]
            self._asked.pop(sub, None)
        return detached

    async def _unsubscribe(self, conn: live_docs.Connection | None, detached: list[str]) -> None:
        for sub in detached:
            if conn is None or conn is not self._conn:
                break
            try:
                await conn.send(json.dumps({"type": "unsubscribe", "id": sub}))
                await self._subscribe_next()        # one the server had yet to answer left its place
            except OSError:
                pass

    async def handle(self, text: str) -> None:
        try:
            frame = json.loads(text)
        except ValueError:
            return
        if not isinstance(frame, dict):
            return
        kind, sub = frame.get("type"), frame.get("id")
        if kind in ("data", "subscribe_success", "ka"):
            self._connected = True      # the server took the set-up: a later drop starts the backoff again
        if kind == "ka":
            self._heard_ka()
            # An answer that never comes holds its place for one whole interval between keepalives.
            self._asked = {s: True for s, waited in self._asked.items() if not waited}
        if kind == "ka" or sub in self._asked:
            self._asked.pop(sub, None)
            await self._subscribe_next()
        if kind == "subscribe_error" and self._subs.get(sub) == "":
            # The person's own subscription refused: this connection ends (``_subscription_ended``), and
            # the backoff keeps growing. Noted now, as the socket may close before that task gets there.
            self._dropped = True
        if kind == "data" and isinstance(frame.get("event"), dict):
            await self.on_thin_event(frame["event"])
        elif kind == "subscribe_success" and sub in self._subs:
            conv = self._subs[sub]
            if conv == "":
                # A person event after resume's initial read but before confirmation can go unannounced.
                self._kick_person()
                return
            self.subscribed.add(conv)
            if conv in self._joining:
                self._joining.discard(conv)
                self._spawn(self._since_joined(conv))
        elif kind == "broadcast_error" and sub in self._subs:
            # AppSync could not deliver an event to this subscription, which stays up: read what it missed.
            conv = self._subs[sub]
            if conv == "":
                self._kick_person()
            else:       # a burst is one read and at most one more: it leaves other channels their turn
                self._one_delivery(self._missed, self._missed_again, conv, self._read_missed)
        elif kind == "subscribe_error" and sub in self._subs:
            conv = self._subs.pop(sub)
            self.subscribed.discard(conv)
            recover = None
            if conv:
                # Block immediate resubscription by refresh: the delayed attempts below are the only ones.
                recover = self.still_member(conv)
                self._refused[conv] = self._refused.get(conv, 0) + 1
                self._joining.discard(conv)
            self._spawn(self._subscription_ended(self._conn, conv, recover))

    async def on_thin_event(self, event: dict) -> None:
        """A thin event has no content and is never shown: it raises ``head`` and starts a catch-up,
        at most one in flight per conversation. One for a sequence the cache has changes nothing."""
        if event.get("org") != self.org or not isinstance(event.get("seq"), int):
            return
        if event.get("person") is not None:
            if event["person"] == self.me.get("sub"):
                self.stats["person"] += 1
                self._kick_person()
            return
        conv = event.get("conv")
        if not isinstance(conv, str) or conv not in self.members:
            return
        self.stats["thin"] += 1
        head, have = await self._db(self._note, conv, event["seq"])
        if head > have:
            self._kick(conv)
        await self._retain()

    def _note(self, db: DB, conv: str, seq: int) -> tuple[int, int]:
        head = chat_cache.note_head(db, self.org, conv, seq)
        return head, int((chat_cache.conv_row(db, self.org, conv) or {}).get("have") or 0)

    def _moved_on(self, conv: str) -> None:
        self.members.discard(conv)
        self.created.discard(conv)
        self.failed_threads.pop(conv, None)
        self._refused.pop(conv, None)   # joining again subscribes again
        self._epoch[conv] = self._epoch.get(conv, 0) + 1
        self._again.discard(conv)

    def _epoch_of(self, conv: str) -> tuple[int, int]:
        return self._gen, self._epoch.get(conv, 0)

    def unchanged_epoch(self) -> Callable[[str], bool]:
        """Pin removals before the server identifies a conversation, including a new one."""
        gen, epochs = self._gen, self._epoch.copy()
        return lambda conv: self._epoch_of(conv) == (gen, epochs.get(conv, 0))

    def write_memberships(self) -> Callable[[str], bool]:
        """Pin memberships before a channel name or request lookup identifies the conversation."""
        unchanged = self.unchanged_epoch()
        known = self.members | self.created
        return lambda conv: conv in known and unchanged(conv) and (conv in self.members or conv in self.created)

    def still_member(self, conv: str, *, cached: bool = False) -> Callable[[], bool]:
        """A check that the person is still in ``conv`` as they are now: false once they left or were
        removed (``drop`` moves the epoch before the cache row goes), even after joining it again, whose
        membership a page read for this one is not."""
        epoch = self._epoch_of(conv)
        # Writes also check the cache row in their transaction. A creator can write
        # before the first member event puts the conversation in the live set.
        def eligible() -> bool:
            return conv in self.members or (cached and conv in self.created)

        # A purge may already have advanced the epoch while its old row is still visible.
        known = eligible()
        return lambda: known and self._epoch_of(conv) == epoch and eligible()

    async def confirm(self) -> None:
        """``refresh`` for a read that must know its memberships first: those asking together share one."""
        if self._confirming is None or self._confirming.done():
            self._confirming = asyncio.get_running_loop().create_task(self.refresh())
        await asyncio.shield(self._confirming)

    def membership_unconfirmed(self, conv: str) -> bool:
        """The first bootstrap has yet to settle and this link has no removal for the conversation."""
        return not self._epoch.get(conv) and (not self._bootstrap_accepted or self._bootstrap_lock.locked())

    def _kick(self, conv: str) -> None:
        running = self._catching.get(conv)
        if running is not None and not running.done():
            self._again.add(conv)       # the running catch-up may have read the head before this one
            return
        self._again.discard(conv)      # a new task covers any wake left by a failed one
        self._catching[conv] = asyncio.get_running_loop().create_task(self._catch_up_in_turn(conv))

    def _serial(self, conv: str) -> asyncio.Lock:
        """Held while a page of ``conv`` is read, applied and its edits read again, by a catch-up and by
        the read after a subscription is confirmed alike: a slow reread of an older edit then cannot
        replace the newer text another one saved meanwhile."""
        loop = asyncio.get_running_loop()
        held = self._serials.get(conv)
        if held is None or held[0] is not loop:
            held = self._serials[conv] = (loop, asyncio.Lock())
        return held[1]

    def _turn(self) -> asyncio.Semaphore:
        loop = asyncio.get_running_loop()
        if self._gate is None or self._gate[0] is not loop:
            self._gate = (loop, asyncio.Semaphore(AT_ONCE))
        return self._gate[1]

    async def _catch_up_in_turn(self, conv: str) -> int:
        async with self._turn():
            applied = 0
            while conv in self.members:
                epoch = self._epoch_of(conv)
                try:
                    applied += await self.catch_up(conv)
                except ChatError as e:      # catch_up handled membership refusals against their epoch
                    log.debug("brindle: catching up %s was refused: %s", conv, e)
                except Exception:  # noqa: BLE001 - unknown: nothing is deleted, the next connect catches up
                    log.debug("brindle: catching up %s failed", conv, exc_info=True)
                # Leaving clears old wakes. A wake after rejoining belongs to a fresh catch-up,
                # still owned by this task so disconnect waits for it too.
                if self._epoch_of(conv) == epoch or conv not in self._again:
                    break
                self._again.discard(conv)
            return applied

    @staticmethod
    def _transient_read(error: Exception) -> bool:
        return not isinstance(error, ChatError) or (
            error.code not in ("not_a_member", "account_changed")
            and (error.status >= 500 or error.status in (408, 429))
        )

    async def _reconnect(self, conn: live_docs.Connection | None) -> None:
        """End only the affected connection, keeping the run loop's growing backoff."""
        if conn is not None and conn is self._conn and not self._dropped:
            self._dropped = True
            await _shut(conn)

    async def _read_owed(self, conn: live_docs.Connection | None, conv: str, error: Exception) -> None:
        """A read owed again that failed for the moment: nothing else retries it while the link stays up,
        so reconnect (with backoff), which reads what is owed."""
        if self._transient_read(error) and conv in self.members:
            await self._reconnect(conn)

    async def _read_missed(self, conv: str) -> None:
        while True:
            self._missed_again.discard(conv)
            await self._since_joined(conv)
            if conv not in self._missed_again:
                return

    async def _since_joined(self, conv: str) -> None:
        """A conversation joined while connected: the bootstrap that listed it was read before its
        subscription was confirmed, and a message posted in between reached no socket here. One read
        from ``have`` learns the server's head; the usual catch-up takes any further pages."""
        if conv not in self.members:
            return
        epoch, conn = self._epoch_of(conv), self._conn
        async with self._turn(), self._serial(conv):
            if self._epoch_of(conv) != epoch or conv not in self.members:
                return
            have = int((await self._db(chat_cache.conv_row, self.org, conv) or {}).get("have") or 0)
            try:
                page = await self._read_page(conv, epoch, have)
            except Exception as e:  # noqa: BLE001 - a failed confirmation may be the only read of the head
                if isinstance(e, ChatError) and (e.code == "not_a_member" or e.status == 404):
                    got = _REMOVED
                else:
                    log.debug("brindle: reading a newly joined conversation %s failed", conv, exc_info=True)
                    if self._transient_read(e) and self._epoch_of(conv) == epoch and conv in self.members:
                        await self._reconnect(conn)
                    return
            else:
                try:
                    await self.reread_pending(conv, epoch)      # owed from before a restart or a failed read
                    got = await self._take_page(conv, epoch, page)
                except ChatError as e:
                    if e.code != "not_a_member" and e.status != 404:
                        raise
                    got = _REMOVED
        if got is _REMOVED:
            # Removed, and maybe added back while this was pending: only the membership it read is dropped.
            if self._epoch_of(conv) == epoch and conv in self.members:
                await self.drop(conv)
        elif got:
            self._kick(conv)        # more than a page: the head the page gave is now cached

    async def catch_up(self, conv: str) -> int:
        """``events(after=have)`` while ``have < head``; each page applied in one transaction that moves
        ``have``. Returns how many events were applied."""
        applied, owed = 0, True
        conn = self._conn
        used_wake = False
        live = self.still_member(conv)
        epoch = self._epoch_of(conv)
        while live():
            try:
                async with self._serial(conv):
                    if not live():
                        return applied
                    if owed:        # a read of an edit that failed before, or before a restart
                        owed = False
                        await self.reread_pending(conv, epoch)
                    row = await self._db(chat_cache.conv_row, self.org, conv) or {}
                    if not live():
                        return applied
                    have, head = int(row.get("have") or 0), int(row.get("head") or 0)
                    if have >= head:
                        if conv in self._again:
                            self._again.discard(conv)
                            owed = True     # a kick can be for a read owed since this began (``reread_soon``)
                            continue
                        return applied
                    try:
                        page = await self._read_page(conv, epoch, have)
                    except Exception as e:
                        if not self._transient_read(e) or not live():
                            raise
                        # Spend at most one coalesced wake. A silent socket may never send another.
                        if used_wake or conv not in self._again:
                            await self._reconnect(conn)
                            raise
                        self._again.discard(conv)
                        used_wake = owed = True
                        continue
                    got = await self._take_page(conv, epoch, page)
            except ChatError as e:
                if e.code != "not_a_member" and e.status != 404:
                    raise
                got = _REMOVED
            if got is _REMOVED:
                # Removed, and maybe added back while a read was pending: only the membership it read is dropped.
                if live():
                    await self.drop(conv)
                return applied
            if not got:     # discarded (the conversation moved on), or a gap in the page
                return applied
            applied += got
        return applied

    async def _read_page(self, conv: str, epoch: tuple[int, int], have: int) -> dict | None:
        """Keep the membership lookahead inside the same recovery path as the first fetch.
        None means the removal stands."""
        page = await self._server(self.api.events, conv, have, PAGE)
        self.stats["fetches"] += 1
        return None if await self._removed(conv, epoch, page, have) else page

    async def _removed(self, conv: str, epoch: tuple[int, int], page: dict, after: int) -> bool:
        """A removal can belong to a previous membership. Look ahead for the rejoin before
        applying anything from that page, keeping the normal cache writes one page at a time."""
        removed = False
        while self._epoch_of(conv) == epoch and conv in self.members:
            events = [e for e in page.get("events") or [] if isinstance(e, dict)
                      and isinstance(e.get("seq"), int) and e["seq"] > after]
            mine = [e for e in events if e.get("t") == "member" and e.get("sub") == self.me.get("sub")]
            if mine:
                removed = max(mine, key=lambda e: e["seq"]).get("change") != "added"
            if not removed:
                return False
            if not events:
                return True
            after = max(e["seq"] for e in events)
            if not page.get("more") and after >= int(page.get("head") or 0):
                return True
            page = await self._server(self.api.events, conv, after, PAGE)
            self.stats["fetches"] += 1
        return False

    async def _take_page(self, conv: str, epoch: tuple[int, int], page: dict | None) -> Any:
        """A fetched page applied, then what its events leave to read again: the same for a catch-up and
        for the read after a subscription is confirmed.
        How many events were applied, or ``_REMOVED``."""
        if page is None:
            return _REMOVED
        changed: list[str] = []
        got = await self._db(self._apply, conv, epoch, page, changed)
        if not got:
            return got
        self.stats["applied"] += got
        for doc in changed:
            self._one_delivery(self._plan_syncs, self._plans_again, doc, self._sync_plan)
        # A conv event says what changed (a name, a Slack link: b2) and never the new value: the page
        # left the conversation owed a read, made here with the edits'.
        await self.reread_pending(conv, epoch)
        return got

    async def reread_pending(self, conv: str, epoch: tuple[int, int]) -> None:
        """Every applied edit whose message is not read again yet (c1). An edit event names its message and
        carries no text; ``have`` moves past it when the page is applied, so the read still owed is kept
        in the cache with it and dropped once it succeeded: one that failed (or a restart before it) is
        read at the next catch-up or connect instead of leaving the old text for good. A ``conv`` event's
        read of the conversation itself is owed the same way, once for all of them."""
        owed = await self._db(chat_cache.pending_rereads, self.org, conv)
        for root, target in owed:
            if root == chat_cache.CONV_REREAD:
                continue
            if root:
                await self.reread_reply(conv, root, target, epoch)
            else:
                await self.reread(conv, target, epoch)
        if any(root == chat_cache.CONV_REREAD for root, _ in owed):
            await self.reread_conv(conv, epoch)

    async def reread_conv(self, conv: str, epoch: tuple[int, int] | None = None) -> bool:
        """The conversation read again from the server (after a ``conv`` event) and kept on the cached
        row, unless it was removed meanwhile. As ``reread``: a refusal that says the person is no
        longer a member goes to the caller, any other failure leaves the cached row as it was, and
        the read still owed (its links unknown, ``chat_cache.linked_channels``). An answer whose links were
        kept settles the reads owed by the conv events applied before it was asked for; one without
        links, or older than the cached row, settles nothing."""
        epoch = self._epoch_of(conv) if epoch is None else epoch
        settles = [target for root, target in await self._db(chat_cache.pending_rereads, self.org, conv)
                   if root == chat_cache.CONV_REREAD]
        conn = self._conn
        try:
            got = (await self._server(self.api.conversation, conv)).get("conversation") or {}
        except ChatError as e:
            if e.code == "not_a_member" or e.status == 404:
                raise
            log.debug("brindle: reading conversation %s again was refused: %s", conv, e)
            await self._read_owed(conn, conv, e)
            return False
        except Exception as e:  # noqa: BLE001 - the cached row stays; the reconnect reads it again
            log.debug("brindle: reading conversation %s again failed", conv, exc_info=True)
            await self._read_owed(conn, conv, e)
            return False

        def put(db: DB) -> bool:
            if self._epoch_of(conv) != epoch or conv not in self.members:
                return False
            if not chat_cache.keep_conv(db, self.org, conv, got, settles=settles):
                return False        # an older answer than the cached row's: still owed
            if settles and "links" in got:
                self.wake("library")
            self._publish(db, "conv", conv=conv)
            return True

        return await self._db(put)

    async def reread(self, conv: str, seq: int, epoch: tuple[int, int] | None = None) -> bool:
        """Message ``seq`` of the conversation's own log read again from the server (after an ``edit``
        event), and the cached copy replaced, unless the conversation was removed meanwhile. A refusal
        that says the person is no longer a member goes to the caller; any other failure leaves the
        cached text as it was. Whether the read is settled: the server answered (the pending read is
        dropped), not that the cache changed."""
        epoch = self._epoch_of(conv) if epoch is None else epoch
        conn = self._conn
        try:
            page = await self._server(self.api.around, conv, seq, 0)
        except ChatError as e:
            # A 404 can refer to the message alone. Keep the edit pending like an empty read.
            if e.code == "not_a_member":
                raise
            log.debug("brindle: reading %s:%s again was refused: %s", conv, seq, e)
            await self._read_owed(conn, conv, e)
            return False
        except Exception as e:  # noqa: BLE001 - the cached text stays; the reconnect reads it again
            log.debug("brindle: reading %s:%s again failed", conv, seq, exc_info=True)
            await self._read_owed(conn, conv, e)
            return False
        found = [m for m in page.get("messages") or [] if isinstance(m, dict) and m.get("seq") == seq]

        def put(db: DB) -> bool:
            if self._epoch_of(conv) != epoch or conv not in self.members:
                return False
            if found:
                if chat_cache.replace_message(db, self.org, conv, found[0]):
                    self._publish(db, "message", conv=conv, seq=seq)
            elif any(r["seq"] == seq for r in chat_cache.messages(db, self.org, conv, seq - 1, 1)):
                return False        # an answer without the message the cache still holds: read again later
            chat_cache.settle_reread(db, self.org, conv, 0, seq)
            return True

        return await self._db(put)

    async def reread_reply(self, conv: str, root: int, seq: int, epoch: tuple[int, int] | None = None) -> bool:
        """As ``reread``, for reply ``seq`` of thread ``root``. Only a reply the cache holds is read: one it
        does not is read when its thread is opened, and keeping it alone would hide the older ones."""
        epoch = self._epoch_of(conv) if epoch is None else epoch

        def held(db: DB) -> bool:
            return any(r["seq"] == seq for r in chat_cache.messages(db, self.org, conv, seq - 1, 1, thread=root))

        if not await self._db(held):
            def settle(db: DB) -> bool | None:
                if self._epoch_of(conv) != epoch or conv not in self.members:
                    return False
                if chat_cache.settle_reread(db, self.org, conv, root, seq, unless_held=True):
                    return True
                return None         # its thread's page was applied meanwhile, maybe from before the edit

            settled = await self._db(settle)
            if settled is not None:
                return settled
        conn = self._conn
        try:
            page = await self._server(self.api.thread, conv, root, seq - 1, 1)
        except ChatError as e:
            # A missing thread root also gives a generic 404.
            if e.code == "not_a_member":
                raise
            log.debug("brindle: reading %s:%s/%s again was refused: %s", conv, root, seq, e)
            await self._read_owed(conn, conv, e)
            return False
        except Exception as e:  # noqa: BLE001 - the cached reply stays; the reconnect reads it again
            log.debug("brindle: reading %s:%s/%s again failed", conv, root, seq, exc_info=True)
            await self._read_owed(conn, conv, e)
            return False
        found = [r for r in page.get("replies") or [] if isinstance(r, dict) and r.get("seq") == seq]

        def put(db: DB) -> bool:
            if self._epoch_of(conv) != epoch or conv not in self.members:
                return False
            if found:
                chat_cache.apply_thread(db, self.org, conv, root, {**page, "replies": found})
                self._publish(db, "message", conv=conv, seq=seq, root=root)
            else:
                return False        # an answer without the reply the cache holds: read again later
            chat_cache.settle_reread(db, self.org, conv, root, seq)
            return True

        return await self._db(put)

    async def _sync_plan(self, doc: str) -> None:
        """Sync a local build off the chat cache thread. A notice during a read needs another pass."""
        from brindle.pro import shared_docs

        owner, gen = self.me.get("sub"), self._gen

        def sync() -> None:
            db = self._db_factory()
            try:
                share = shared_docs.plan_share_for_doc(db.conn, doc, owner)
                if (share and share["org_id"] in (None, self.org) and gen == self._gen
                        and not self._stopping and not self.off):
                    shared_docs.sync(db, share["plan_id"], background=True)
            finally:
                if self._db_factory is DB:
                    db.conn.close()

        while not self._stopping and gen == self._gen:
            self._plans_again.discard(doc)
            try:
                await asyncio.to_thread(sync)
            except Exception:  # noqa: BLE001 - a later notice or the regular sync can pick it up
                log.debug("brindle: channel plan sync failed", exc_info=True)
            if doc not in self._plans_again:
                return

    def _apply(self, db: DB, conv: str, epoch: tuple[int, int], page: dict, changed: list[str] | None = None) -> Any:
        """A fetched page, unless the conversation was removed since it was asked for."""
        if self._epoch_of(conv) != epoch or conv not in self.members:
            return 0
        events = [e for e in page.get("events") or [] if isinstance(e, dict) and isinstance(e.get("seq"), int)]
        before = chat_cache.conv_row(db, self.org, conv) or {}
        floor = int(page.get("floor") or 0)
        got = chat_cache.apply_events(db, self.org, conv, events, head=int(page.get("head") or 0), floor=floor)
        # Even an empty page can evict messages and their threads without moving have.
        if got or floor > int(before.get("floor") or 0):
            row = chat_cache.conv_row(db, self.org, conv) or {}
            have = int(before.get("have") or 0)
            new = [e for e in events if have < e["seq"] <= int(row.get("have") or 0)]
            if any(e.get("t") in ("member", "conv", "session", "work", "status") for e in new):
                self.forget_directory()
            if floor > int(before.get("floor") or 0) or any(e.get("t") != "plan" for e in new):
                self._publish(db, "message", conv=conv, seq=row.get("have"))
            docs = dict.fromkeys(e["doc"] for e in new if e.get("t") == "plan" and isinstance(e.get("doc"), str))
            if docs:
                from brindle.daemon.library_listings import forget_listings

                forget_listings()
                if changed is not None:
                    changed.extend(docs)
                for doc in docs:
                    self._publish(db, "plan", conv=conv, doc=doc)
            # ``@here`` writes no Inbox row (the client notifies), so each new one is said. History is what was
            # there before the person joined, or before chat came on here (a wiped cache reads it all again);
            # with no join date, so is all of a first read (``have`` 0).
            joined = json.loads(before.get("row") or "{}").get("joined_at")
            since = max(joined or 0, chat_cache.person(db, self.org, "on_since") or 0)
            for e in new if have or joined is not None else ():
                by = e.get("by") if isinstance(e.get("by"), dict) else {}
                if by.get("sub") == self.me.get("sub") or e.get("deleted") or (e.get("at") or 0) < since:
                    continue
                if e.get("t") == "thread" and e.get("here") is True and isinstance(e.get("thread_seq"), int):
                    self._publish(db, "here", conv=conv, seq=e["seq"], at=e.get("at"),
                                  root=e.get("root"), reply=e["thread_seq"])
                elif e.get("t") == "message" and any(isinstance(to, dict) and to.get("here") is True
                                                     for to in e.get("to") or []):
                    self._publish(db, "here", conv=conv, seq=e["seq"], at=e.get("at"))
            # A request's card shows in its channel to everyone there, not only its two parties, whose
            # person log names it too: the conversation's own event is what tells everyone else's open card.
            for request in dict.fromkeys(e.get("request") for e in new if e.get("t") == "request"):
                if isinstance(request, str):
                    self._publish(db, "request", request=request, conv=conv)
        return got

    def _conversation_removed(self, db: DB, conv: str) -> None:
        from brindle import bus, inbox_team

        sub = self.expected_sub or self.me.get("sub")
        if sub:
            inbox_team.forget_conv(db, sub, self.org, conv)
        self._publish(db, "conv", conv=conv, removed=True)
        self.wake("library")       # removal can resolve a Library row waiting on this channel's links
        bus.publish(db, inbox_team.CHANGED)     # what was never sent there is now listed in the Inbox

    async def drop(self, conv: str) -> None:
        """The person left or was removed: nothing more is fetched for the conversation, and its cache
        is deleted before anything else happens to it (section 5.15)."""
        self._moved_on(conv)
        # A rejoin or reconnect during the purge must keep its own subscription.
        conn, detached = self._conn, self._detach(conv)

        await self._db(self._forget, conv)
        await self._unsubscribe(conn, detached)

    def _forget(self, db: DB, conv: str) -> None:
        chat_cache.forget_conv(db, self.org, conv)
        self._conversation_removed(db, conv)

    def _kick_person(self) -> None:
        if self._person is not None and not self._person.done():
            self._person_again = True
            return
        self._person = asyncio.get_running_loop().create_task(self._quietly(self.read_person_log()))

    async def read_person_log(self) -> None:
        """The person log from the stored cursor, each event applied in order and the cursor moved past
        it; what arrived meanwhile is read before it returns."""
        conn = self._conn
        used_wake = False
        while True:
            try:
                await self._read_person_pages()
                return
            except Exception as e:
                if not self._transient_read(e):
                    raise
                # Spend at most one pending wake. With none left, reconnect with backoff
                # from the last applied cursor even if no further notification arrives.
                if not used_wake and self._person_again:
                    used_wake = True
                    continue
                await self._reconnect(conn)
                raise

    async def _read_person_pages(self) -> None:
        while True:
            self._person_again = False
            if self.off is not None:
                # Off here: the cache, cursor included, is gone. The bootstrap says whether it came on.
                await self.settings_changed()
                if self.off is not None:
                    if self._person_again:
                        continue
                    return
            # A page read before a switch-off is dropped where the switch finds it: its cursor would go
            # into the cache the switch deleted, and a bootstrap that brings chat back reads from its head.
            gen = self._gen
            cursor = int(await self._db(chat_cache.person, self.org, "cursor") or 0)
            try:
                page = await self._server(self.api.person_events, cursor)
            except ChatError as e:
                # A refusal that means off (a server that closes the person log with Team chat) is that
                # word itself. Read once: a bootstrap that answers all the same waits for the next event.
                if e.code not in OFF:
                    raise
                await self.settings_changed()
                if self._person_again:
                    continue
                return
            events = sorted((e for e in page.get("events") or []
                             if isinstance(e, dict) and isinstance(e.get("seq"), int) and e["seq"] > cursor),
                            key=lambda e: e["seq"])
            stale = False
            for event in events:
                if self._gen != gen:
                    stale = True
                    break
                await self.on_person_event(event)
                if not await self._db(self._move_cursor, gen, int(event["seq"])):
                    stale = True
                    break
            # A stale page is dropped, not a wake-up heard meanwhile (it may be the one that switches chat
            # on again): that is read again from the top, as the cache stands now.
            if stale or not (page.get("more") and events):
                if not self._person_again:
                    return

    def _move_cursor(self, db: DB, gen: int, seq: int) -> bool:
        """The person log's cursor past ``seq``, unless Team chat was switched off since its page was
        read (``switched_off`` moves the generation before it queues the deletion on this thread)."""
        if self._gen != gen:
            return False
        chat_cache.set_person(db, self.org, "cursor", seq)
        return True

    def _kick_inbox(self) -> None:
        """On the link's loop: read the Inbox feed in the background, one read at a time, so no event
        waits on it. Asked again while one is in flight, it makes one more pass. A request belongs to
        the generation it was made in: a switch-off retires it, started or not, and none is taken while
        chat is off."""
        if self.off is not None:
            return
        self._inbox_asked = self._gen
        self._one_delivery(self._inbox_reads, self._inbox_again, "", self._read_inbox_in_turn)

    async def _read_inbox_in_turn(self, key: str) -> None:
        while True:
            self._inbox_again.discard(key)
            gen = self._inbox_asked
            if self._stopping or gen != self._gen:
                return
            try:
                await asyncio.to_thread(self._read_inbox, gen)
            except Exception:  # noqa: BLE001 - the next event or the watch's poll reads it again
                log.debug("brindle: reading the inbox failed", exc_info=True)
            if self._stopping or key not in self._inbox_again:
                return

    @contextmanager
    def _inbox_wanted(self, gen: int) -> Iterator[bool]:
        with self._inbox_fence:
            yield not self._stopping and self._gen == gen

    def _read_inbox(self, gen: int) -> None:
        """inbox_team.poll, which publishes inbox.changed when the feed changed; when it read nothing
        new (or couldn't read), inbox.changed all the same, so the app reads its Inbox again. A link
        stopped (the account may be changing) or switched off since ``gen`` keeps and publishes nothing."""
        from brindle import bus, inbox_team

        db = self._db_factory()
        try:
            if not inbox_team.poll(db, guard=lambda: self._inbox_wanted(gen)):
                with self._inbox_wanted(gen) as wanted:
                    if wanted:
                        bus.publish(db, inbox_team.CHANGED)
        finally:
            db.conn.close()

    async def on_person_event(self, event: dict) -> None:
        """One event of the person log: a membership, another device's read marker, the Inbox, a work
        request or the profile."""
        kind, conv = event.get("t"), event.get("conv")
        if kind == "member" and isinstance(conv, str):
            if event.get("change") == "added":
                await self.refresh()
            else:
                await self.drop(conv)
        elif kind == "read" and isinstance(conv, str):
            from brindle import inbox_team

            read_seq = int(event.get("read_seq") or 0)
            thread = event.get("thread")
            if type(thread) is int and thread > 0:
                def thread_read(db: DB) -> str | None:
                    owner = (chat_cache.person(db, self.org, "me") or {}).get("sub")
                    if owner:
                        inbox_team.note_thread_read(db, owner, self.org, conv, thread, read_seq)
                    return owner

                owner = await self._db(thread_read)
                if inbox_team.has_unresolved_chat_read(owner, self.org, conv, thread):
                    self._kick_inbox()
            elif not thread:
                def read(db: DB) -> str | None:
                    owner = (chat_cache.person(db, self.org, "me") or {}).get("sub")
                    if chat_cache.set_read(db, self.org, conv, read_seq, int(event.get("mentions") or 0)):
                        self._publish(db, "read", conv=conv)
                        if owner:
                            inbox_team.note_conv_read(db, owner, self.org, conv, read_seq)
                    return owner

                owner = await self._db(read)
                if inbox_team.has_unresolved_chat_read(owner, self.org, conv, None):
                    self._kick_inbox()
        elif kind == "inbox":
            # A chat Inbox row (c2, spec.md 5.9): the feed is read now, not at the next poll, and in
            # the background: the server writes this just before the `read` with the new count.
            self._kick_inbox()
        elif kind == "settings":
            await self.settings_changed()
        elif kind == "request" and conv not in self.members:
            # A conversation held here tells its open cards from its own `request` event (_apply).
            await self._db(self._publish, "request", request=event.get("request"), conv=conv)
        elif kind == "profile":
            # Another device changed the handle or the notification settings: GET /chat serves the cached
            # `me`, so it is read again (the bootstrap saves it and publishes `state`) before the app hears.
            await self.settings_changed()

    async def settings_changed(self) -> None:
        """An admin changed the organization's chat settings (a ``settings`` person event, or the person
        log refusing with ``chat_off``): the bootstrap is read again, so the app's create form and sidebar
        follow at once (UC-34, UC-92). Team chat switched off deletes the cache as the bootstrap's refusal
        always does. The server keeps the person's own subscription open for `settings` events while chat
        is off, so the event that switches it on reads the bootstrap again and brings chat back; if the
        server ends that subscription, ``_subscription_ended`` closes the connection."""
        self.disk_epoch = object()
        self._disk_changed.set()
        try:
            await self.refresh()
        except ChatError as e:
            if e.code not in OFF:
                raise
            await self.switched_off(e.code)

    async def _subscription_ended(self, conn: live_docs.Connection | None, conv: str,
                                  recover: Callable[[], bool] | None) -> None:
        """Recheck membership and settings. Losing the person log requires a reconnect, but a
        conversation can recover on the same socket after a delay, longer each time it is refused and
        interrupted by disconnect. A burst of refusals (the server is busy) shares one recheck."""
        try:
            recheck = self._one_delivery(self._rechecks, self._rechecks_again, "", self._recheck)
            if recheck is not None:
                await asyncio.shield(recheck)
        except Exception:  # noqa: BLE001 - a failed refresh must not strand the channel on a live socket
            if not recover:
                raise
            log.debug("brindle: chat refresh after subscription refusal failed", exc_info=True)
        finally:
            # Close only the socket that lost the person subscription, even if the refresh failed.
            if not conv and conn is not None:
                await _shut(conn)
        delays = (*live_docs.BACKOFF, RECHECK)
        # Up to half as long again, so many people's links refused at once don't all ask again at once.
        delay = delays[min(self._refused.get(conv, 1), len(delays)) - 1] * random.uniform(1, 1.5)
        if recover and recover() and conn is self._conn and await self._busy_wait(delay):
            if recover() and conn is self._conn and conv not in self._subs.values():
                self._joining.add(conv)
                await self._subscribe(conv, channel(self.org, conv))

    async def _recheck(self, key: str) -> None:
        while True:
            self._rechecks_again.discard(key)
            await self.settings_changed()
            if key not in self._rechecks_again:
                return

    # the outbox (section 5.5)
    async def drain_outbox(self, *, wait: bool = True) -> None:
        """Every conversation with a waiting chat row, oldest first, each on its own delivery, so one
        conversation waiting out ``chat_busy`` holds up none of the others. ``wait`` False only starts
        them: the connection's set-up and the upload pass go on, and the socket's events with them."""
        from brindle import plan_outbox

        owner = self.me.get("sub")
        if not owner:
            return
        started = []
        for doc in await self._db(plan_outbox.chat_docs_waiting, owner, f"{self.org}/"):
            conv = doc.split("/", 1)[1]
            if "/" not in conv:     # a session's rows (<org>/s/<root>) have their own sender
                started.append(self._kick_outbox(conv))
        if wait:
            await asyncio.gather(*(asyncio.shield(t) for t in started if t is not None))

    def _kick_outbox(self, conv: str) -> asyncio.Task | None:
        """On the link's loop: the conversation's one delivery. One already in flight is not started
        again (that would send the same waiting row twice at once): it makes one more pass when its
        current one ends, for whatever was queued meanwhile."""
        self._stalled.discard(conv)     # started, whatever for: its rows wait for nothing now
        return self._one_delivery(self._outbound, self._outbound_again, conv, self._deliver_rows)

    def _one_delivery(self, running: dict[str, asyncio.Task], again: set[str], key: str,
                      make: Callable[[str], Awaitable[None]]) -> asyncio.Task | None:
        """On the link's loop: ``key``'s one delivery task in ``running``. One in flight is joined and
        marked in ``again``, so it makes one more pass for what was queued meanwhile."""
        current = running.get(key)
        if current is not None and not current.done():
            again.add(key)
            return current
        if self._stopping:
            return None
        task = asyncio.get_running_loop().create_task(make(key))
        running[key] = task
        self._tasks.add(task)

        def done(t: asyncio.Task) -> None:
            self._tasks.discard(t)
            if running.get(key) is t:
                del running[key]
            if not t.cancelled() and t.exception() is not None:
                log.debug("brindle: a chat delivery failed", exc_info=t.exception())

        task.add_done_callback(done)
        return task

    async def _owner(self) -> str:
        owner = self.me.get("sub") or (await self._db(chat_cache.person, self.org, "me") or {}).get("sub")
        if not owner:
            raise RuntimeError("Team chat has not read who is signed in yet")
        return owner

    async def _busy_wait(self, seconds: float) -> bool:
        """Wait out ``chat_busy`` while the link is live; False, at once, when the connection ends (or
        the link stops) first: the rows keep waiting and the next connect sends them."""
        ended = self._ended
        if self._stopping or not self._up or ended is None or ended.is_set():
            return False
        timer = asyncio.ensure_future(self._wait(seconds))
        stop = asyncio.ensure_future(ended.wait())
        try:
            await asyncio.wait((timer, stop), return_when=asyncio.FIRST_COMPLETED)
        finally:
            for pending in (timer, stop):
                pending.cancel()
            await asyncio.gather(timer, stop, return_exceptions=True)
        return not ended.is_set() and self._up and not self._stopping

    async def deliver(self, conv: str, item: tuple[str, str, dict] | None = None, kind: str = "chat") -> list[dict]:
        """``item`` (``client_id``, ``tail``, ``body``) written to the outbox, then the conversation's
        waiting rows sent in order, on its one delivery (joined if one is in flight). On ``chat_busy`` it
        waits the time the server named and sends the same row again, while the link is live. Returns
        the rows still to show the person."""
        from brindle import plan_outbox

        owner = await self._owner()
        doc = f"{self.org}/{conv}"
        if item:
            await self._db(plan_outbox.queue_chat, owner, doc, item, kind=kind)
        task = self._kick_outbox(conv)
        if task is not None:
            await asyncio.shield(task)
        return await self._db(plan_outbox.chat_rows, owner, doc)

    async def _deliver_rows(self, conv: str) -> None:
        from brindle import plan_outbox
        from brindle.service.errors import network_error

        owner = await self._owner()
        doc = f"{self.org}/{conv}"

        def send() -> dict:
            db = self._db_factory()
            read_roots: list[int | None] = []
            took: list[int] = []        # the sequences the server gave what this pass sent
            failed: list[bool] = []     # a send failed for the moment: the row and those after it wait
            try:
                def dispatch(tail: str, body: dict) -> dict:
                    try:
                        reply = self.api.outbox_send(conv, tail, body)
                    except Exception as e:
                        status = getattr(e, "status", None)
                        if network_error(e) or (isinstance(status, int)
                                                and (not 400 <= status < 500 or status in (401, 408, 429))):
                            failed.append(True)
                        raise
                    if tail == "/read":
                        root = body.get("root")
                        read_roots.append(root if type(root) is int and root > 0 else None)
                    if tail == "/messages" and isinstance(reply, dict) and type(reply.get("seq")) is int:
                        took.append(reply["seq"])
                    return reply

                result = plan_outbox.deliver_chat(db, owner, doc, dispatch,
                                                  resolve_library=lambda text: _pasted_library_doc(text, self.api))
                # Take request locks only after releasing the conversation's delivery lock.
                for request in plan_outbox.confirmed_launches(db, owner, doc):
                    from brindle.daemon.routes_chat import resume_accept

                    try:
                        resume_accept(db, self, owner, doc, request)
                    except Exception:
                        log.warning("brindle: could not resume accepted work request %s", request)
                stopped = bool(failed) and any(row["state"] == "waiting" for row in result["rows"])
                return {**result, "read_roots": read_roots, "took": max(took, default=0), "stopped": stopped}
            finally:
                db.conn.close()

        while True:
            self._outbound_again.discard(conv)
            result = await self._server(send)
            await self._db(self._publish, "pending", conv=conv)
            if result["took"] and conv in self.members and not self._stopping:
                # The server's answer says where the conversation's head is now: fetch up to it here,
                # so the person's own message (and any they missed) shows even if the socket that
                # should announce it is dead and nobody knows yet.
                head, have = await self._db(self._note, conv, result["took"])
                if head > have:
                    self._kick(conv)
            if not self._stopping and result.get("read_roots"):
                from brindle import inbox_team

                if any(inbox_team.has_unresolved_chat_read(owner, self.org, conv, root)
                       for root in result["read_roots"]):
                    self._kick_inbox()
            if self._stopping:
                return
            if result["busy"] is None:
                if conv in self._outbound_again:
                    continue
                if result["stopped"]:
                    self._await_proof(conv)
                else:
                    self._stalled.discard(conv)
                    self._failing.discard(conv)
                return
            if not await self._busy_wait(result["busy"]):
                return

    def _await_proof(self, conv: str) -> None:
        """On the link's loop: the server could not be reached for a moment while the socket says all is
        well. The conversation's rows wait for the socket to show it is alive (``_proved``). The socket
        is asked to, now, once for all the conversations that fail together: while any still fails, the
        server is taken as still away, and a ping for every send it fails (or for every conversation
        that joins them) would send each waiting row again a round trip later. A connection that ends
        sends the rows at its next connect, as ever, and so does one that is not up."""
        ended = self._ended
        if self._stopping or not self._up or ended is None or ended.is_set():
            return
        # Still failing: waiting here, or being sent again right now. Not one whose delivery ended some
        # other way (it raised), which would keep every later failure from asking.
        self._failing = {c for c in self._failing
                         if c in self._stalled or (c in self._outbound and not self._outbound[c].done())}
        if not self._failing:
            self._ask_owed = True
        self._failing.add(conv)
        self._stalled.add(conv)
        # Owed until it is sent: a ping that was out as the failures began was asked before them, so
        # its answer starts the rows once and proves nothing about now.
        if self._ask_owed and self._check_socket():
            self._ask_owed = False

    def _proved(self, answer: bool = False) -> None:
        """On the link's loop: the open socket showed it is alive, by a frame or by the ``answer`` to a
        ping. The path to the server works, so the rows that wait since a send failed for the moment go
        again. An answer always starts them: pings are ``PING_EVERY`` apart, but for the one asked for
        as the failures began. Frames can come many a second, so one starts them only that long after
        the last start. A server that keeps failing is thus asked again about as often as its socket is
        pinged, and a socket that never answers a ping starts them by its next frame (a ``ka``, an
        event)."""
        if not self._stalled or not self._up:
            return
        now = asyncio.get_running_loop().time()
        if not answer and self._proved_at is not None and now - self._proved_at < PING_EVERY:
            return
        self._proved_at = now
        self._start_stalled()

    def _start_stalled(self) -> None:
        """On the link's loop: every conversation whose rows wait since a send failed for the moment
        sends them again, each in its own order on its one delivery."""
        for conv in sorted(self._stalled):
            self._kick_outbox(conv)

    def _check_socket(self) -> bool:
        """On the link's loop: ping the open socket now, not at its next turn. False when a ping is out
        already, or there is no socket to ask."""
        beat = self._beat
        if beat is None or beat.pinged is not None:
            return False
        beat.alive = min(beat.alive, asyncio.get_running_loop().time() - PING_EVERY)
        self._look_now()
        return True

    # the person's presence
    def saw_person(self) -> None:
        """From any thread (the app's ``POST /v1/chat/presence``): the person is using the app now. Kept
        in memory for the next heartbeat; nothing is sent here. A link waiting to connect again stops
        waiting (``_nudge``): they are looking at it."""
        self.person_at = self._clock()
        loop = self._loop
        if loop is not None and not self._stopping and not loop.is_closed():
            try:
                loop.call_soon_threadsafe(self._nudge)
            except RuntimeError:      # the loop closed meanwhile
                pass

    def _presence_on(self) -> bool:
        return bool(self._upload and self._up and self.off is None and self._presence_offered and not self._stopping)

    def _follow_presence(self) -> None:
        """One heartbeat loop while the link is live, chat is on and the last accepted bootstrap offers
        ``presence``; none otherwise. Synchronous: no beat comes due between a change and this."""
        if not self._presence_on():
            if self._presence is not None:
                self._presence.cancel()
                self._presence = None
        elif self._presence is None or self._presence.done():
            self._presence = self._spawn(self.keep_presence())

    def _beat_wait(self) -> float:
        """Seconds until a heartbeat may be tried again, 0 when one may be now."""
        left = self._beat_due - self._clock()
        return left if 0 < left <= PRESENCE_EVERY else 0.0      # a clock set back holds nothing up

    async def keep_presence(self) -> None:
        """While this connection lasts: every ``PRESENCE_EVERY`` seconds, say the person is here if they
        are (``_person_here``). A beat that fails waits for the next one, on a new connection too."""
        while True:
            try:
                if not self._beat_wait() and await self._person_here() and self._presence_on():
                    self._beat_due = self._clock() + PRESENCE_EVERY
                    await self._server(self.api.presence, self._presence_on)
            except Exception:  # noqa: BLE001 - presence never drops the link
                log.debug("brindle: the presence heartbeat failed", exc_info=True)
            if not await self._busy_wait(self._beat_wait() or PRESENCE_EVERY):
                return

    async def _person_here(self) -> bool:
        """Whether the person used the app or typed in a session under ``PRESENCE_FRESH`` seconds ago.
        What agents do never counts."""
        from brindle import tmux

        try:
            typed = await asyncio.to_thread(tmux.last_input, typed=True)
        except tmux.TmuxError:
            typed = None
        at = max((t for t in (typed, self.person_at) if t is not None), default=None)
        return at is not None and self._clock() - at < PRESENCE_FRESH

    # s2: the local sessions (section 5.11)
    async def upload_sessions(self) -> None:
        """While the link is live: every ``UPLOAD_EVERY`` seconds one uploader pass (status and renewal),
        then every session's waiting rows and any chat row still waiting."""
        from brindle.pro import session_log

        session_log.on_queued = self.wake_session
        self.uploader.org, self.uploader.owner = self.org, self.expected_sub or self.me.get("sub")
        while self._up and not self._stopping:
            try:
                await asyncio.to_thread(self.uploader.tick, self._clock())
                await self.deliver_sessions()
                await self.drain_outbox(wait=False)
                if await self._db(chat_cache.person, self.org, "photo_pending"):
                    await self._server(self._flush_photo)
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001 - the next pass tries again
                log.debug("brindle: a session upload pass failed", exc_info=True)
            await self._wait(UPLOAD_EVERY)

    def wake_session(self, root_id: str) -> None:
        """From any thread: send a session's waiting rows now, on the link's loop (``session_log.on_queued``)."""
        loop = self._loop
        if loop is None or self._stopping or loop.is_closed() or not self._up:
            return
        try:
            loop.call_soon_threadsafe(self._kick_session, root_id)
        except RuntimeError:      # the loop closed meanwhile
            pass

    async def deliver_sessions(self) -> None:
        """Every session with waiting rows, each on its own delivery, started and not waited for: one
        waiting out ``chat_busy`` holds up neither the others nor the uploader's next pass."""
        from brindle import plan_outbox

        owner = self.me.get("sub")
        if not owner:
            return
        for doc in await self._db(plan_outbox.chat_docs_waiting, owner, f"{self.org}/s/"):
            self._kick_session(doc.split("/s/", 1)[1])

    def _kick_session(self, root_id: str) -> asyncio.Task | None:
        """On the link's loop: the session's one delivery (joined, for one more pass, if in flight)."""
        return self._one_delivery(self._session_out, self._session_again, root_id, self._deliver_session_rows)

    async def deliver_session(self, root_id: str) -> None:
        """A session's waiting rows (``<org>/s/<root>``), in order, through ``session_log.send_row``, on
        its one delivery."""
        task = self._kick_session(root_id)
        if task is not None:
            await asyncio.shield(task)

    async def _deliver_session_rows(self, root_id: str) -> None:
        from brindle import plan_outbox
        from brindle.pro import session_log

        owner = self.me.get("sub")
        if not owner:
            return
        doc = session_log.doc(self.org, root_id)

        def send() -> dict:
            db = self._db_factory()
            try:
                owed = session_log.log_delete_state(db, root_id)
                done = plan_outbox.deliver_chat(
                    db, owner, doc, lambda tail, body: session_log.send_row(
                        db, self.api, root_id, tail, body, account=(self.org, owner)),
                    kind="session")
                if session_log.log_delete_state(db, root_id) != owed:
                    # The app shows what the delete owes (waiting, unconfirmed): it reads the session again.
                    session_log.tell_session_changed(db, self.org, root_id)
                return done
            finally:
                if self._db_factory is DB:
                    db.conn.close()

        while not self._stopping:
            self._session_again.discard(root_id)
            result = await self._server(send)
            if self._stopping:
                return
            if result["busy"] is None:
                if root_id in self._session_again:
                    continue
                return
            if not await self._busy_wait(result["busy"]):
                return

    async def stop(self) -> None:
        self._stopping = True
        with cache_lock:
            self.photos.clear()
            self.failed_threads.clear()
        self.disk_epoch = object()
        if self._ended is not None:
            self._ended.set()
        conn, self._conn = self._conn, None
        if conn is not None:
            await _shut(conn)
        reads = list(self._inbox_reads.values())
        tasks = [t for t in (self._task, self._person, self._retention, self._disk_monitor,
                             *self._catching.values(), *self._tasks)
                 if t and not t.done() and t not in reads]
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        if reads:       # waited out, never cancelled: cancelling would leave its thread running unowned
            await asyncio.wait(reads)

        def close() -> None:
            if self._cache is not None:
                self._cache.conn.close()
                self._cache = None

        await asyncio.get_running_loop().run_in_executor(self._pool, close)
        self._pool.shutdown(wait=False)


# -- the daemon's link, for whoever is signed in ----------------------------------------------------


_active: ChatLink | None = None
_monitor: AccountLink | None = None
# Route workers can outlive their link. Serialize their final owner check and
# local writes with cache removal, never with a network request or link shutdown.
cache_lock = threading.Lock()


def _forget_org(db: DB, org: str, sub: str | None) -> None:
    from brindle import inbox_team

    with cache_lock:
        owner = sub or (chat_cache.person(db, org, "me") or {}).get("sub")
        chat_cache.forget_org(db, org)
        if _active is not None and _active.org == org:
            _active.photos.clear()
    # The next bootstrap has no old conversation rows to report as gone.
    if owner:
        inbox_team.forget_conv(db, owner, org, None)


def active() -> ChatLink | None:
    """The daemon's running chat link, for the local chat routes (``daemon/routes_chat.py``): None
    until an account is signed in, and outside the daemon."""
    return _active


def unchecked() -> bool:
    """The daemon's monitor has not yet said who is signed in (it just started, or is switching): no link
    then is not the same as signed out."""
    monitor = _monitor
    return monitor is not None and monitor._identity is _UNCHECKED


def recheck_account(*, if_changed: bool = False) -> None:
    """Wake the daemon's monitor even when it has no active link. App reads check the marker first."""
    monitor = _monitor
    if monitor is not None:
        monitor.recheck(if_changed=if_changed)


def recheck_chat(org: str, sub: str) -> None:
    """From any thread, wake the matching link's refused wait after Team chat is enabled."""
    link = _active
    if link is None or link._stopping or not sub or (link.org, link.expected_sub) != (org, sub):
        return
    loop = link._loop
    if loop is None or loop.is_closed():
        return
    try:
        loop.call_soon_threadsafe(link._recheck_kicked.set)
    except RuntimeError:      # the loop closed meanwhile
        pass


def signed_in_account() -> tuple[str, str] | None:
    """The signed-in organization and subject, or None if signed out, not entitled, or air-gapped. Raises
    ``SignInBusy`` when the sign-in can't be read (the keychain is busy) or its entitlement can't be
    confirmed (in its offline grace, or past it and not yet renewed): who may use chat is unknown then,
    unknown is not signed out, and nothing is served or sent until it is known."""
    from brindle.pro import analysis_docs as ad

    try:
        ent = ad.require_entitlement()
        return (ent.org_id, ent.sub) if ent.org_id and ent.sub else None
    except ad.SignInUnconfirmed as e:   # the cache and queue stay for the renewal
        raise ad.SignInBusy(str(e)) from e
    except ad.NotEntitled:      # no account here: no chat link
        return None


def signed_in_org() -> str | None:
    account = signed_in_account()
    return account[0] if account else None


_UNCHECKED = object()       # AccountLink hasn't yet read who is signed in


def _signin_generation() -> str:
    from brindle.pro import auth

    return auth.signin_generation()


class AccountLink:
    """The daemon's chat link (``state.chat_link``): every ``RECHECK`` seconds, and at once when its
    link finds the sign-in replaced, it reads who is signed in and runs one ``ChatLink`` for that person
    and organization. A sign-out or change of either stops the link and deletes the old cache (section
    5.15), and so does a login, logout or org switch in between (the sign-in marker moved), even when the
    same person is back by the next check: the new sign-in gets a fresh link from a fresh boundary. A
    failed sign-in read, or an entitlement in its grace or awaiting renewal, leaves the link and the cache
    alone (its requests are refused meanwhile)."""

    def __init__(self, *, account: Callable[[], tuple[str, str] | None] = signed_in_account,
                 make: Callable[[str], ChatLink] | None = None,
                 wait: Callable[[float], Awaitable[None]] = live_docs._elapse,
                 db_factory: Callable[[], DB] = DB,
                 signin: Callable[[], str] = _signin_generation) -> None:
        self._account = account
        self._make = make or (lambda org: self._chat_link(org))
        self._wait = wait
        self._db_factory = db_factory
        self._read_signin = signin
        self._pending_files = False
        self.link: ChatLink | None = None
        self._retiring: asyncio.Task | None = None      # the last link's stop, which ``stop`` sees through
        # ``_UNCHECKED`` until a check gives a definitive answer: None means checked and signed out, so
        # the first answer, signed out or not, always cleans up what an earlier run left behind.
        self._identity: tuple[str, str] | None | object = _UNCHECKED
        self._signin: str | None = None     # the sign-in generation last reconciled, including signed out
        self._task: asyncio.Task | None = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self._kicked: asyncio.Event | None = None

    @staticmethod
    def _chat_link(org: str) -> ChatLink:
        """The daemon's link for ``org``: its socket takes its token from the api, which is pinned."""
        api = ChatApi(org)
        return ChatLink(api, ChatTransport(api.bearer, api.device_id), upload=True)

    def start(self) -> None:
        global _monitor
        self._task = asyncio.get_running_loop().create_task(self.run())
        _monitor = self

    async def run(self) -> None:
        self._loop, self._kicked = asyncio.get_running_loop(), asyncio.Event()
        while True:
            self._kicked.clear()
            try:
                signin, identity = await asyncio.to_thread(self._read)
            except Exception:  # noqa: BLE001 - unknown is not signed out: the link stays as it is
                log.debug("brindle: couldn't read who is signed in for Team chat", exc_info=True)
            else:
                if identity != self._identity or (identity is not None and signin != self._signin):
                    try:
                        await self._switch(identity, signin)
                    except Exception:  # noqa: BLE001 - the next check switches again
                        log.warning("brindle: the Team chat link couldn't follow the sign-in", exc_info=True)
                elif identity is None:
                    self._signin = signin
            await self._rest()

    def _sweep_files(self) -> None:
        db = self._db_factory()
        try:
            self._pending_files = chat_cache.sweep_files(db)
        finally:
            if self._db_factory is DB:
                db.conn.close()

    def _read(self) -> tuple[str, tuple[str, str] | None]:
        if self._pending_files:
            try:
                self._sweep_files()
            except Exception:  # noqa: BLE001 - a cleanup failure must not mask a change of account
                log.debug("brindle: chat attachment cleanup failed", exc_info=True)
        # The generation first: a sign-in replaced between the two reads leaves the link pinned to the
        # older generation, which its first send finds replaced, so the next check starts it afresh.
        return self._read_signin(), self._account()

    async def _rest(self) -> None:
        """``RECHECK`` seconds, or less when told the sign-in changed (``recheck``): by the link that
        found it replaced, by a sign-in notice, or by an account read that sees the new marker."""
        kicked = self._kicked
        timer = asyncio.ensure_future(self._wait(RECHECK))
        woken = asyncio.ensure_future(kicked.wait()) if kicked is not None else None
        waiting = {timer, woken} - {None}
        try:
            await asyncio.wait(waiting, return_when=asyncio.FIRST_COMPLETED)
        finally:
            for pending in waiting:
                pending.cancel()
            await asyncio.gather(*waiting, return_exceptions=True)

    def recheck(self, *, if_changed: bool = False) -> None:
        """From any thread: read who is signed in now, not at the next ``RECHECK``."""
        loop, kicked = self._loop, self._kicked
        if loop is None or kicked is None or loop.is_closed():
            return
        if if_changed:
            try:
                signin = self._read_signin()
            except OSError:      # an unreadable marker does not establish a change
                return
            if signin == self._signin:
                return
        try:
            loop.call_soon_threadsafe(kicked.set)
        except RuntimeError:      # the loop closed meanwhile
            pass

    async def _switch(self, identity: tuple[str, str] | None, signin: str | None = None) -> None:
        """Retire the previous link and clear foreign caches before publishing the new link."""
        global _active
        old, link = self._identity, self.link
        if link is not None:
            self.link, self._identity = None, _UNCHECKED    # unfinished: the next check switches again
            if _active is link:
                _active = None
            self._retiring = asyncio.ensure_future(link.stop())
            await asyncio.shield(self._retiring)    # cancelled (the daemon stopping), it still finishes
        await asyncio.to_thread(self._forget, old if isinstance(old, tuple) else None, identity, signin)
        if identity:
            org, sub = identity
            link = self._make(org)
            link.expected_sub = sub
            link.api.pinned_signin, link.api.on_replaced = signin, self.recheck
            # Checked only once the link is set up: a failed setup is tried again by the next check.
            self.link, self._identity, self._signin = link, identity, signin
            _active = link
            link.start()
        else:
            self._identity, self._signin = None, signin     # checked, signed out, and cleaned up

    def _forget(self, old: tuple[str, str] | None, keep: tuple[str, str] | None, signin: str | None = None) -> None:
        """On startup too, reuse only a cache known to belong to the signed-in person and read under the
        current sign-in: one kept from before a logout and return (seen only now, after a restart or a
        switch that failed part way) goes, with its queue and session offers."""
        from brindle import bus

        db = self._db_factory()
        try:
            chat_cache.sweep_files(db)
            old_org = old[0] if old else None
            for other in sorted({*chat_cache.orgs(db), *([old_org] if old_org else [])}):
                if other != old_org and keep and other == keep[0]:
                    cached = chat_cache.person(db, other, "me") or {}
                    if (cached.get("sub") == keep[1]
                            and chat_cache.person(db, other, SIGNIN) == signin_key(signin)):
                        continue
                _forget_org(db, other, old[1] if old and other == old_org else None)
                bus.publish(db, "chat.changed", org=other, what="state")
            self._pending_files = chat_cache.pending_files(db)
        finally:
            if self._db_factory is DB:
                db.conn.close()

    async def stop(self) -> None:
        global _active, _monitor
        if _monitor is self:
            _monitor = None
        if self._task is not None and not self._task.done():
            self._task.cancel()
            await asyncio.gather(self._task, return_exceptions=True)
        if self._retiring is not None:
            await asyncio.gather(self._retiring, return_exceptions=True)
        if self.link is not None:
            if _active is self.link:
                _active = None
            await self.link.stop()
