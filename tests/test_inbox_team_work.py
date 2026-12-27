"""The watch reads the team's shared wait snapshots independently of the review queue."""

import asyncio
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit

import pytest
from test_inbox_waiting import add_plan  # noqa: F401 - shared plan fixture

from brindle import bus, chat_cache, inbox_team, inbox_team_work
from brindle.daemon import lifecycle
from brindle.pro import auth, review_queue
from brindle.service import inbox


def work(request, actor="person:ana", waiter="person:me", **fields):
    return dict(kind="work_request", item_id=request, link_target=f"request:{request}", title=request,
                need="work_request", actor_id=actor, waiting_id=waiter, since="2026-12-26T12:00:00Z",
                request_state="submitted", **fields)


class Library:
    sub = "me"
    org = "team"
    generation = "first"

    def __init__(self):
        self.sent = []
        self.received = []
        self.feed = []
        self.queue = []
        self.page = {}
        self.status = 200
        self.during_read = None

    def call(self, method, path, body, *, token, headers=None):
        url = urlsplit(path)
        if url.path == review_queue.PATH:
            return 200, {"requests": self.queue}
        if url.path == inbox_team.FEED:
            return 200, {"items": self.feed}
        if not headers or not headers.get("X-Brindle-Device-Id"):
            return 400, {"error": "device_required"}
        if url.path.endswith("/people"):
            return 200, {"people": [{"sub": "ana", "name": "Ana"}]}
        if url.path.endswith("/waits"):
            if self.status != 200:
                return self.status, {}
            query = parse_qs(url.query)
            if query["direction"] == ["waiting_on_me"]:
                return 200, {"complete": True, "items": self.received}
            page = self.page.get(query.get("cursor", [None])[0], {"complete": True, "items": self.sent})
            if self.during_read:
                action, self.during_read = self.during_read, None
                action()
            return 200, page
        return 404, {}


@pytest.fixture
def server(db, monkeypatch):
    lib = Library()
    for source in (inbox_team, inbox_team_work, review_queue):
        source.clear()
    monkeypatch.setattr(review_queue, "account", lambda *, include_org: (lib, lib.sub, "tok", lib.org))
    monkeypatch.setattr(auth, "signin_generation_or_none", lambda: lib.generation)
    monkeypatch.setattr(inbox, "_my_identity", lambda *_: (lib.sub, lib.org))
    monkeypatch.setattr(inbox, "_setup_items", lambda: [])
    monkeypatch.setattr(inbox, "_org_notices", lambda *args: [])
    yield lib
    for source in (inbox_team, inbox_team_work, review_queue):
        source.clear()


def sent(db):
    return [item for item in inbox.items(db, None) if item.kind == inbox_team.SENT_WORK]


def request_card(request, role, *, waiting):
    return {"item_key": f"chat-req:{request}", "kind": "work_request", "conv": "channel", "org": "team",
            "request": request, "request_role": role, "created_at": 1798282800, "waiting": waiting}


def test_shared_work_waits_enter_and_leave_the_inbox(db, server):
    server.sent = [work("export", asked_at="2026-12-26T11:00:00Z", set_aside=True, set_aside_until="2026-12-30",
                        set_aside_note="After close", future_field={"example": True}),
                   {"kind": "future_kind", "item_id": "future"}]
    server.received = [work("audit", actor="person:me", waiter="org:team")]
    lifecycle._poll_team_waits()

    outgoing, = sent(db)
    assert (outgoing.request_id, outgoing.to_person.name, outgoing.created_at) == ("export", "Ana", 1798282800)
    assert (outgoing.set_aside, outgoing.set_aside_until, outgoing.set_aside_note) == (True, "2026-12-30", "After close")
    assert outgoing.set_aside_at == "2026-12-26T12:00:00Z"
    incoming, = [i for i in inbox.items(db, None) if i.chat and i.chat.request == "audit"]
    assert incoming.inbox_group == "needs_you"
    assert incoming.from_person is None

    server.sent = []
    lifecycle._poll_team_waits()
    assert sent(db) == []


def test_set_aside_without_asked_at_uses_only_a_known_original_time(db, server):
    server.sent = [work("export")]
    lifecycle._poll_team_waits()
    before, = sent(db)
    assert before.created_at is not None

    server.sent = [work("export", set_aside=True), work("audit", set_aside=True)]
    for wait in server.sent:
        wait["since"] = "2026-12-26T13:00:00Z"
    lifecycle._poll_team_waits()

    assert {row.request_id: row.created_at for row in sent(db)} == {"export": before.created_at, "audit": None}


def test_failed_and_incomplete_reads_keep_the_last_complete_rows(db, server):
    def unavailable():
        return any(i.kind == inbox_team.WAITS_UNAVAILABLE for i in inbox.items(db, None))

    server.status = 503
    lifecycle._poll_team_waits()
    assert unavailable()

    server.status = 200
    lifecycle._poll_team_waits()
    assert sent(db) == []
    server.status = 503
    lifecycle._poll_team_waits()
    assert sent(db) == []
    assert not unavailable()

    server.status = 200
    server.sent = [work("export")]

    def interrupted():
        raise RuntimeError

    server.during_read = interrupted
    lifecycle._poll_team_waits()
    assert sent(db) == []
    # A failed background job must release its ticket for the next sweep.
    lifecycle._poll_team_waits()
    kept = sent(db)
    assert kept

    server.page = {
        None: {"complete": False, "cursor": "next", "items": [work("partial")]},
        "next": {"complete": False, "cursor": "next", "items": []},
    }
    lifecycle._poll_team_waits()
    assert sent(db) == kept
    assert not unavailable()

    server.status = 503
    lifecycle._poll_team_waits()
    assert sent(db) == kept
    assert not unavailable()


@pytest.mark.variant("an answer that lands after a switch is dropped, and rows never show to another account")
def test_waits_are_private_to_the_captured_account_and_org(db, server):
    server.sent = [work("export")]
    lifecycle._poll_team_waits()
    assert sent(db)

    def switch_org():
        server.org, server.generation = "other", "second"

    server.sent = [work("late")]
    server.during_read = switch_org
    lifecycle._poll_team_waits()
    assert sent(db) == []

    server.org, server.sub = "team", "other"
    assert sent(db) == []
    server.sub = "me"
    assert [i.request_id for i in sent(db)] == ["export"]


def test_login_during_watch_read_keeps_the_inflight_waits(db, server, monkeypatch):
    from brindle.daemon import routes_actions

    monkeypatch.setattr(routes_actions, "_pro_account", lambda out: SimpleNamespace(cmd_login=lambda *a, **kw: None))
    monkeypatch.setattr(routes_actions, "_spawn", lambda run: run())
    server.sent = [work("export")]
    extra_reads = []

    def login():
        # The watch has captured its page. A second read would replace it with an empty page.
        server.sent = []
        server.during_read = lambda: extra_reads.append(True)
        server.queue = [{"doc_id": "login-review", "title": "Plan", "author": "ana"}]
        routes_actions.account_login(db, {}, {})

    async def watch():
        poll = lifecycle._InboxPoll(lifecycle._poll_team_waits, lambda: 0)
        poll.tick()
        await poll.task

    server.during_read = login
    asyncio.run(watch())
    assert [item.doc for item in inbox.items(db, None) if item.kind == "review_requested"] == ["login-review"]
    assert not extra_reads
    assert [item.request_id for item in sent(db)] == ["export"]


def test_late_poll_does_not_restore_a_settled_request(db, server):
    server.sent = [work("export")]

    def settle_and_refresh():
        server.sent = []
        # An explicit refresh supersedes the background read.
        inbox_team_work.poll(db, (server, server.sub, "tok"), org=server.org, signin=server.generation)

    server.during_read = settle_and_refresh
    lifecycle._poll_team_waits()
    assert sent(db) == []


def test_server_without_wait_route_keeps_the_legacy_review_queue(db, server):
    server.status = 404
    server.queue = [{"doc_id": "ad_old", "title": "Old plan", "author": "ana"}]
    lifecycle._poll_review_queue()
    lifecycle._poll_team_waits()

    items = inbox.items(db, None)
    assert [i.doc for i in items if i.kind == "review_requested"] == ["ad_old"]
    assert not any(i.kind in (inbox_team.SENT_WORK, inbox_team.WAITS_UNAVAILABLE) for i in items)


@pytest.mark.variant("a complete but older waits read must not hide a newer request")
def test_live_inbox_feed_can_advance_beyond_the_last_shared_read(db, server):
    lifecycle._poll_team_waits()
    server.feed = [request_card("new", "assignee", waiting=True)]
    inbox_team.poll(db, signed=(server, server.sub, "tok"))

    row, = [item for item in inbox.items(db, None) if item.item_key == "chat-req:new"]
    assert row.inbox_group == "needs_you"

    server.status = 503
    lifecycle._poll_team_waits()
    row, = [item for item in inbox.items(db, None) if item.item_key == "chat-req:new"]
    assert row.inbox_group == "needs_you"


@pytest.mark.parametrize("action, state, role", [
    ("delete", "canceled", "assignee"),
    pytest.param("answer", "working", "sender",
                 marks=pytest.mark.variant("an answered clarification cannot become a waiting card again")),
])
def test_cached_request_settlement_outlasts_stale_team_waits(db, server, action, state, role):
    question = role == "sender"
    wait = (dict(work("audit", actor="person:me", waiter="person:ana"), need="question", request_state="working")
            if question else work("audit"))
    chat_cache.set_person(db, "team", "me", {"sub": "me"})
    server.received = [wait]
    server.feed = [request_card("audit", role, waiting=True)]
    lifecycle._poll_review_queue()
    lifecycle._poll_team_waits()

    def cards():
        return [item for item in inbox.items(db, None) if item.chat and item.chat.request == "audit"]

    assert [card.chat.waiting for card in cards()] == [True]
    server.feed = [request_card("audit", role, waiting=False)] if question else []
    lifecycle._poll_review_queue()
    before = len(bus.tail(db, kinds=(inbox_team.CHANGED,)))
    chat_cache.apply_events(db, "team", "channel", [
        {"t": "request", "request": "audit", "state": state, "action": action, "seq": 1,
         "at": 1798286700 if question else 1798286400},
    ])
    assert [card.chat.waiting for card in cards()] == ([False] if question else [])
    assert len(bus.tail(db, kinds=(inbox_team.CHANGED,))) > before

    server.status = 503
    lifecycle._poll_team_waits()
    assert [card.chat.waiting for card in cards()] == ([False] if question else [])

    server.status = 200
    if question:
        wait["since"] = "2026-12-26T12:10:00Z"
        lifecycle._poll_team_waits()
        assert [card.chat.waiting for card in cards()] == [True]
    else:
        server.received = [work("audit-again")]
        lifecycle._poll_team_waits()
        assert any(item.chat and item.chat.request == "audit-again" for item in inbox.items(db, None))


def test_newer_feed_answer_takes_precedence_over_an_old_clarification(db, server):
    server.received = [dict(work("audit", actor="person:me", waiter="person:ana"),
                            need="question", request_state="working")]
    server.feed = [request_card("audit", "sender", waiting=True)]
    lifecycle._poll_review_queue()
    lifecycle._poll_team_waits()

    server.feed[0].update(waiting=False, created_at=1798286700)
    lifecycle._poll_review_queue()
    card, = [item for item in inbox.items(db, None) if item.chat and item.chat.request == "audit"]
    assert not card.chat.waiting


@pytest.mark.variant("ending the wait must not drop the set aside details")
def test_working_request_keeps_set_aside_when_a_later_event_arrives(db, server):
    chat_cache.set_person(db, "team", "me", {"sub": "me"})
    server.received = [dict(work("audit", set_aside=True, set_aside_until="2026-12-30", set_aside_note="After close"),
                            request_state="working")]
    server.feed = [request_card("audit", "assignee", waiting=True)]
    lifecycle._poll_review_queue()
    chat_cache.apply_events(db, "team", "channel", [
        {"t": "request", "request": "audit", "state": "working", "action": "answer", "seq": 1, "at": 1798286700},
    ])
    lifecycle._poll_team_waits()

    card, = [item for item in inbox.items(db, None) if item.chat and item.chat.request == "audit"]
    assert (card.chat.waiting, card.set_aside, card.set_aside_until, card.set_aside_note) == (
        False, True, "2026-12-30", "After close",
    )


@pytest.mark.variant("sent work settles from the feed when the waits read is down")
def test_completed_sent_work_leaves_the_shelf_despite_a_failed_waits_read(db, server):
    chat_cache.set_person(db, "team", "me", {"sub": "me"})
    server.sent = [dict(work("audit", set_aside=True), request_state="working")]
    lifecycle._poll_team_waits()
    pending, = sent(db)
    assert pending.request_id == "audit" and pending.created_at is None

    chat_cache.apply_events(db, "team", "channel", [
        {"t": "request", "request": "audit", "state": "completed", "action": "complete", "seq": 1, "at": 1798286700},
    ])
    server.status = 503
    lifecycle._poll_team_waits()
    assert sent(db) == []


@pytest.mark.variant("a new wait must not undo a dismissal")
def test_wait_metadata_does_not_restore_a_dismissed_work_request(db, server):
    server.feed = [request_card("audit", "assignee", waiting=True)]
    inbox_team.poll(db, signed=(server, server.sub, "tok"))
    card, = [item for item in inbox.items(db, None) if item.item_key == "chat-req:audit"]
    inbox.dismiss_item(db, card.to_json())

    server.received = [work("audit", actor="person:me", waiter="person:ana", set_aside=True,
                            set_aside_until="2026-12-30", set_aside_note="After close")]
    lifecycle._poll_team_waits()
    assert not any(item.item_key == "chat-req:audit" for item in inbox.items(db, None))


def test_repeated_waits_and_feed_copies_share_one_row(db, server, add_plan):
    ask = work("export")
    review_plan, _ = add_plan(1)
    owned, _ = add_plan(2)
    server.page = {
        None: {"complete": False, "cursor": "next", "items": [ask]},
        "next": {"complete": True, "items": [ask]},
    }
    server.received = [
        dict(kind="plan", item_id="doc1", title="Review", need=need, actor_id="person:me",
             waiting_id="person:other-owner", since=ask["since"], link_target="library:doc1")
        for need in ("required_review", "review_rule")
    ]
    server.queue = [{"doc_id": "doc1", "title": "Previous title", "author": "ana"}]
    server.feed = [request_card("export", "sender", waiting=False)]
    lifecycle._poll_team_waits()
    # Waits arrive first. The queue then enriches the same review without duplicating it.
    review, = [i for i in inbox.items(db, None) if i.doc == "doc1" or i.visual_id == review_plan]
    assert review.from_person.sub == "other-owner"
    lifecycle._poll_review_queue()

    items = inbox.items(db, None)
    assert [item.kind for item in items if item.item_key == "chat-req:export"] == [inbox_team.SENT_WORK]
    review, = [item for item in items if item.doc == "doc1" or item.visual_id == review_plan]
    assert (review.inbox_group, review.detail, review.from_person.sub) == ("needs_you", "Previous title", "ana")
    assert [item.waiting_approval.plan for item in items if item.waiting_approval] == [owned]
    assert [item.kind for item in inbox.items(db, "/repo") if item.item_key == "chat-req:export"] == ["chat_work_request"]

    server.feed[0]["waiting"] = True
    lifecycle._poll_review_queue()
    assert [item.inbox_group for item in inbox.items(db, None) if item.item_key == "chat-req:export"] == [
        "needs_you",
    ]

    # The shared read now reverses the wait as soon as Ana asks a question.
    # Its first answer can arrive before the feed labels that same card waiting.
    server.feed[0]["waiting"] = False
    server.page.clear()
    question = dict(work("export", actor="person:me", waiter="person:ana"),
                    need="question", request_state="working")
    server.received.extend((question, question))
    lifecycle._poll_review_queue()
    lifecycle._poll_team_waits()
    review, = [i for i in inbox.items(db, None) if i.doc == "doc1" or i.visual_id == review_plan]
    assert review.from_person.sub == "ana"

    card, = [item for item in inbox.items(db, None) if item.item_key == "chat-req:export"]
    assert (card.inbox_group, card.chat.request_role, card.chat.conv, card.chat.waiting) == (
        "needs_you", "sender", "channel", True,
    )
    assert sent(db) == []

    server.feed.clear()
    lifecycle._poll_review_queue()
    card, = [item for item in inbox.items(db, None) if item.item_key == "chat-req:export"]
    assert (card.inbox_group, card.chat.request_role) == ("needs_you", "sender")
    assert card.from_person.name == "Ana"

    server.received = [wait for wait in server.received if wait["need"] != "question"]
    server.sent = [dict(ask, request_state="working")]
    lifecycle._poll_team_waits()
    assert [item.kind for item in inbox.items(db, None) if item.item_key == "chat-req:export"] == [inbox_team.SENT_WORK]

    # The assignee's question is an outgoing wait, but the work was sent to them.
    server.sent = [dict(question, actor_id="person:ana", waiting_id="person:me")]
    server.feed = [request_card("export", "assignee", waiting=True)]
    lifecycle._poll_review_queue()
    lifecycle._poll_team_waits()
    card, = [item for item in inbox.items(db, None) if item.item_key == "chat-req:export"]
    assert (card.kind, card.inbox_group, card.chat.request_role) == ("chat_work_request", "from_team", "assignee")

    server.sent = []
    server.received.append(dict(question, need="work_request"))
    lifecycle._poll_team_waits()
    card, = [item for item in inbox.items(db, None) if item.item_key == "chat-req:export"]
    assert (card.kind, card.inbox_group, card.chat.request_role) == ("chat_work_request", "from_team", "assignee")

    server.feed.clear()
    lifecycle._poll_review_queue()
    assert not any(item.item_key == "chat-req:export" for item in inbox.items(db, None))
