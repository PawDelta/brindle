"""The shared Team chat wait read, refreshed by the watch and on login."""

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
    set_aside_at: str | None
    until: str | None
    note: str | None


@dataclass(frozen=True)
class Snapshot:
    incoming: tuple[Wait, ...] | None
    sent: tuple[InboxItemDTO, ...]
    outgoing_questions: frozenset[str]
    names: dict[str, str]


_lock = Lock()
_seen: dict[tuple[str, str], Snapshot] = {}
_pending: dict[tuple[str, str], tuple[str | None, object]] = {}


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


def _wait(raw: dict) -> Wait | None:
    kind = raw["kind"]
    if kind not in ("work_request", "plan"):
        return None
    id_ = raw["item_id"]
    target = "request" if kind == "work_request" else "library"
    if not id_ or raw["link_target"] != f"{target}:{id_}":
        raise ValueError("invalid wait link")
    since = _epoch(raw["since"])
    set_aside = raw.get("set_aside") is True
    asked = raw.get("asked_at")
    # Older servers report the ask in since until set-aside resets that clock.
    asked_at = None if set_aside else since
    if asked is not None:
        asked_at = _epoch(asked)
    return Wait(kind, id_, mask(raw["title"]), raw["need"], raw["actor_id"], raw["waiting_id"], since, asked_at,
                raw.get("request_state"), set_aside, raw["since"] if set_aside else None,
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
            if item is not None:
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


def _names(read) -> dict[str, str]:
    try:
        status, body = read("/people")
        if status == 200:
            return {p["sub"]: name for p in body.get("people", []) if (name := p.get("name") or p.get("handle"))}
    except (KeyError, TypeError, auth.AuthError, OSError):
        pass
    return {}


def _sent(waits: tuple[Wait, ...], names: dict[str, str], previous: Snapshot | None) -> tuple[InboxItemDTO, ...]:
    requests = {w.id: w for w in waits if w.kind == "work_request" and w.need == "work_request"}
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
                                 set_aside=wait.set_aside, set_aside_at=wait.set_aside_at,
                                 set_aside_until=wait.until, set_aside_note=wait.note))
    return tuple(rows)


def poll(db, signed, *, org: str | None, signin: str | None, coalesce: bool = False) -> None:
    client, sub, token = signed
    if not org or not token:
        return
    key = sub, org
    ticket = (signin, object())
    with _lock:
        # Login and the watch can discover the same sign-in on different threads.
        if signin != auth.signin_generation_or_none():
            return
        if coalesce and key in _pending and _pending[key][0] == signin:
            return
        previous = _seen.get(key)
        _pending[key] = ticket
    try:
        path = f"/orgs/{quote(org, safe='')}/chat"
        headers = {"X-Brindle-Device-Id": chat_cache.device_id()}

        def read(tail: str) -> tuple[int, dict]:
            return client.call("GET", path + tail, None, token=token, headers=headers)

        sent = _pages(read, "i_am_waiting_on")
        incoming = _pages(read, "waiting_on_me") if sent is not None else None
        result = None
        if incoming is not None and sent is not None:
            names = _names(read) if incoming or sent else {}
            questions = frozenset(w.id for w in sent if w.kind == "work_request" and w.need == "question")
            result = Snapshot(incoming, _sent(sent, names, previous), questions, names)
    except (AttributeError, KeyError, TypeError, ValueError, auth.AuthError, OSError):
        # A complete empty read is also known. Only a first failure needs a notice.
        result = previous if previous is not None else Snapshot(None, (), frozenset(), {})
    except BaseException:
        # An unexpected failure must not block the next background read.
        with _lock:
            if _pending.get(key) is ticket:
                del _pending[key]
        raise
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


def incoming_request(wait: Wait, org: str, names: dict[str, str]) -> InboxItemDTO:
    key = f"chat-req:{wait.id}"
    question = wait.need == "question"
    return InboxItemDTO(kind="chat_work_request", reason="Asked you" if question else "Asked for work",
                        excerpt=wait.title, item_key=key,
                        created_at=wait.asked_at, from_person=person(wait.waiter, names),
                        chat=ChatInboxDTO(key=key, org=org, conv="", request=wait.id,
                                          request_role="sender" if question else "assignee", waiting=True),
                        set_aside=wait.set_aside, set_aside_until=wait.until, set_aside_note=wait.note)
