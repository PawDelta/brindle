"""The shared Team chat wait read, refreshed by the existing Inbox poll."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from threading import Lock
from urllib.parse import quote, urlencode

from brindle import bus, chat_cache, inbox_team
from brindle.pro import auth
from brindle.redact import mask
from brindle.service.dto import ChatInboxDTO, InboxItemDTO, PersonDTO

_PAGE_LIMIT = 20


@dataclass(frozen=True)
class Wait:
    kind: str
    id: str
    title: str
    need: str
    actor: str
    waiter: str
    since: int
    asked_at: int | None
    state: str | None
    set_aside: bool
    until: str | None
    note: str | None


@dataclass(frozen=True)
class Snapshot:
    incoming: tuple[Wait, ...] | None
    sent: tuple[InboxItemDTO, ...]


_lock = Lock()
_seen: dict[tuple[str, str], Snapshot] = {}
_pending: dict[tuple[str, str], object] = {}


def current(sub: str | None, org: str | None) -> Snapshot | None:
    with _lock:
        return _seen.get((sub, org)) if sub and org else None


def clear() -> None:
    with _lock:
        _seen.clear()
        _pending.clear()


def _epoch(text: str) -> int:
    at = datetime.fromisoformat(text)
    if at.tzinfo is None:
        raise ValueError("wait time has no time zone")
    return int(at.timestamp())


def _wait(raw: dict) -> Wait:
    kind = raw["kind"]
    id_ = raw["item_id"]
    target = "request" if kind == "work_request" else "library"
    if not id_ or kind not in ("work_request", "plan") or raw["link_target"] != f"{target}:{id_}":
        raise ValueError("invalid wait link")
    since = _epoch(raw["since"])
    set_aside = raw.get("set_aside") is True
    asked = raw.get("asked_at")
    # Older servers report the ask in since until set-aside resets that clock.
    asked_at = None if set_aside else since
    if asked is not None:
        asked_at = _epoch(asked)
    return Wait(kind, id_, mask(raw["title"]), raw["need"], raw["actor_id"], raw["waiting_id"], since, asked_at,
                raw.get("request_state"), set_aside,
                raw.get("set_aside_until"), raw.get("set_aside_note"))


def _pages(read, direction: str) -> tuple[Wait, ...] | None:
    query = {"direction": direction}
    waits = {}
    # A failed backing read and a continuation have the same envelope. Bound
    # work on this poll even if the server keeps sealing the same position.
    for _ in range(_PAGE_LIMIT):
        status, body = read(f"/waits?{urlencode(query)}")
        if status == 404 and "cursor" not in query and body.get("error") is None:
            return None
        if status == 403 and body.get("error") in ("chat_off", "entitlement_required"):
            return None
        if status != 200 or not isinstance(body.get("items"), list):
            raise ValueError("could not read team waits")
        for raw in body["items"]:
            item = _wait(raw)
            key = (item.id, item.need, item.actor, item.waiter, item.since)
            waits[key] = item
        if body.get("complete") is True:
            return tuple(waits.values())
        cursor = body.get("cursor")
        if body.get("complete") is not False or not isinstance(cursor, str) or not cursor or cursor == query.get("cursor"):
            break
        query["cursor"] = cursor
    raise ValueError("incomplete team waits")


def person(identity: str, names: dict[str, str]) -> PersonDTO | None:
    kind, _, sub = identity.partition(":")
    return PersonDTO(sub=sub, name=names.get(sub)) if kind == "person" and sub else None


def _sent(read, waits: tuple[Wait, ...], previous: Snapshot | None) -> tuple[InboxItemDTO, ...]:
    requests = {w.id: w for w in waits if w.kind == "work_request"}
    if not requests:
        return ()
    names = {}
    try:
        status, body = read("/people")
        if status == 200:
            names = {p["sub"]: p.get("name") or p.get("handle") for p in body.get("people", [])}
    except (KeyError, TypeError, auth.AuthError, OSError):
        pass
    old_rows = {i.request_id: i for i in previous.sent} if previous else {}
    rows = []
    for request, wait in requests.items():
        key = f"chat-req:{request}"
        teammate = person(wait.actor, names)
        old = old_rows.get(request)
        if teammate and not teammate.name and old and old.to_person and teammate.sub == old.to_person.sub:
            teammate = old.to_person
        asked = wait.asked_at
        if asked is None and old is not None:
            asked = old.created_at
        rows.append(InboxItemDTO(kind=inbox_team.SENT_WORK, reason="Work requested", detail=wait.title, created_at=asked,
                                 to_person=teammate, item_key=key, request_id=request, read=True,
                                 set_aside=wait.set_aside, set_aside_until=wait.until, set_aside_note=wait.note))
    return tuple(rows)


def poll(db, signed, *, org: str | None, signin: str | None) -> None:
    client, sub, token = signed
    if not org or not token:
        return
    key = sub, org
    ticket = object()
    with _lock:
        previous = _seen.get(key)
        _pending[key] = ticket
    path = f"/orgs/{quote(org, safe='')}/chat"
    try:
        headers = {"X-Brindle-Device-Id": chat_cache.device_id()}

        def read(tail: str) -> tuple[int, dict]:
            return client.call("GET", path + tail, None, token=token, headers=headers)

        sent = _pages(read, "i_am_waiting_on")
        incoming = _pages(read, "waiting_on_me") if sent is not None else None
        result = Snapshot(incoming, _sent(read, sent, previous)) if (
            incoming is not None and sent is not None) else None
    except (AttributeError, KeyError, TypeError, ValueError, auth.AuthError, OSError):
        # A complete empty read is also known. Only a first failure needs a notice.
        result = previous if previous is not None else Snapshot(None, ())
    with _lock:
        # A manual refresh can finish while the watch's read is still in flight.
        if _pending.get(key) is not ticket:
            return
        del _pending[key]
        if signin != auth.signin_generation_or_none() or previous == result:
            return
        if result is None:
            _seen.pop(key, None)
        else:
            _seen[key] = result
    bus.publish(db, inbox_team.CHANGED)


def incoming_request(wait: Wait, org: str) -> InboxItemDTO:
    key = f"chat-req:{wait.id}"
    question = wait.need == "question"
    return InboxItemDTO(kind="chat_work_request", reason="Asked you" if question else "Asked for work",
                        excerpt=wait.title, item_key=key,
                        created_at=wait.asked_at, from_person=person(wait.waiter, {}),
                        chat=ChatInboxDTO(key=key, org=org, conv="", request=wait.id,
                                          request_role="sender" if question else "assignee", waiting=True),
                        set_aside=wait.set_aside, set_aside_until=wait.until, set_aside_note=wait.note)
