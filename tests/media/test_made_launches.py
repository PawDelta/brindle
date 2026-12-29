"""Launches the person makes: create, edit, end, move, hold, offers from dated stories, and a sentence read back."""

from contextlib import closing
from datetime import datetime, timedelta, timezone

import pytest

from brindle.daemon import routes_media, routes_media_email, routes_media_launch, routes_media_support
from brindle.media import made_launches, metering, queue
from brindle.media.adapters import HttpResponse
from brindle.media.adapters.x import XAdapter
from brindle.media.batch import DraftConflict
from brindle.media.email import accounts, delivery
from brindle.media.email.model import get as get_email
from brindle.media.store import MediaStore
from brindle.media.types import DraftState, Platform
from brindle.service.errors import ServiceError

from .media_fixtures import Clock, add_account, add_story, assert_media_ok, media_store  # noqa: F401 - fixtures
from .test_adapters import FakeHttp
from .test_api import api  # noqa: F401 - the fixture
from .test_email import MC_KEY, Newsletter, mailchimp  # noqa: F401 - the fixture

LAUNCH_AT = datetime(2026, 12, 17, 9, tzinfo=timezone.utc)


class At:
    def __init__(self, when):
        self.when = when

    def now(self):
        return self.when


@pytest.fixture
def media(monkeypatch):
    monkeypatch.setattr(routes_media_support, "SystemClock", Clock)
    monkeypatch.setattr(routes_media, "SystemClock", Clock)
    with closing(MediaStore()) as store:
        store.set_switch(True)
        add_account(store, Platform.X)


def make(api, **fields):
    body = {"name": "Winter Blend", "launchAt": LAUNCH_AT.isoformat(),
            "about": "Order by 18 December to get it before the holidays.", "hold": "none", **fields}
    response = api("POST", "/v1/media/launches", json=body)
    assert_media_ok(response)
    return response.json()


def calendar_ids(api):
    return {post["id"] for post in api("GET", "/v1/media/calendar").json()["posts"]}


def test_discard_ends_a_partly_sent_launch_without_publishing_its_remaining_slot(api, media):
    with closing(MediaStore()) as store:
        add_account(store, Platform.BLUESKY)
    launch = make(api, networks=["x", "bluesky"])
    day = next(post for post in launch["posts"] if post["phase"] == "day")
    path = f"/v1/media/launches/{launch['id']}"
    assert_media_ok(api("POST", f"{path}/posts/{day['id']}/approve"))
    with closing(MediaStore()) as store:
        assert len(queue.send_due(store, At(LAUNCH_AT), {"x": XAdapter()})) == 1

    ended = api("POST", f"{path}/end", json={"revision": launch["revision"], "choice": "discard"})
    assert_media_ok(ended)
    with closing(MediaStore()) as store:
        assert not queue.due(store, At(LAUNCH_AT))
        assert [tuple(row) for row in store.conn.execute(
            "SELECT account_id, state FROM media_deliveries WHERE state = 'sent'"
        )] == [("x", "sent")]


@pytest.mark.parametrize("action", [
    pytest.param("approve", marks=pytest.mark.variant("Approving from an out-of-date window must not queue words it never showed.")),
    pytest.param("send-now", marks=pytest.mark.variant("Sending now must also check the displayed revision.")),
])
def test_launch_post_action_refuses_a_revision_changed_in_calendar(api, media, action):
    launch = make(api)
    day = next(post for post in launch["posts"] if post["phase"] == "day")
    updated = api("PUT", f"/v1/media/calendar/drafts/{day['id']}", json={
        "revision": day["revision"], "status": "draft", "date": LAUNCH_AT.date().isoformat(),
        "text": "New words for the launch.", "slots": [{"accountId": "x", "dueAt": day["at"]}],
    })
    assert_media_ok(updated)
    path = f"/v1/media/launches/{launch['id']}/posts/{day['id']}/{action}"
    assert api("POST", path, json={"revision": day["revision"]}).status_code == 409
    assert_media_ok(api("POST", path, json={"revision": updated.json()["revision"]}))


@pytest.mark.parametrize("choice", [
    pytest.param("drafts", marks=pytest.mark.variant(
        "Ending a launch with the drafts option must retain its unsent calendar posts as editable drafts.")),
    pytest.param("discard", marks=pytest.mark.variant(
        "Discarding a launch with nothing sent must remove every one of its posts.")),
])
def test_create_edit_and_end_a_launch(api, media, choice):
    launch = make(api, hold="page", pageUrl="fernhill.coffee/winter-blend")
    assert launch["pageUrl"] == "https://fernhill.coffee/winter-blend" and launch["state"] == "running"
    assert [post["phase"] for post in launch["posts"]] == ["before", "day", "after"]
    assert {post["status"] for post in launch["posts"]} == {"draft"}
    assert all(post["platforms"] == ["x"] for post in launch["posts"])
    post_ids = {post["id"] for post in launch["posts"]}
    assert post_ids <= calendar_ids(api)

    edited = api("PUT", f"/v1/media/launches/{launch['id']}", json={"revision": launch["revision"], "name": "Winter Blend 2"})
    assert_media_ok(edited)
    assert edited.json()["name"] == "Winter Blend 2" and edited.json()["launchAt"] == launch["launchAt"]
    stale = api("PUT", f"/v1/media/launches/{launch['id']}", json={"revision": launch["revision"], "about": "x"})
    assert stale.status_code == 409

    ended = api("POST", f"/v1/media/launches/{launch['id']}/end", json={"revision": edited.json()["revision"], "choice": choice})
    assert_media_ok(ended)
    assert ended.json()["state"] == "ended" and ended.json()["posts"] == []
    kept = calendar_ids(api) & post_ids
    assert kept == (post_ids if choice == "drafts" else set())
    assert all(post["status"] == "draft" for post in api("GET", "/v1/media/calendar").json()["posts"]
               if post["id"] in kept)
    again = api("POST", f"/v1/media/launches/{launch['id']}/end", json={"revision": ended.json()["revision"], "choice": choice})
    assert again.status_code == 409


def test_moving_the_date_moves_its_posts_and_flags_dated_lines(api, media):
    launch = make(api)
    day = next(post for post in launch["posts"] if post["phase"] == "day")
    after = next(post for post in launch["posts"] if post["phase"] == "after")
    approved = api("POST", f"/v1/media/launches/{launch['id']}/posts/{after['id']}/approve")
    assert_media_ok(approved)
    launch = approved.json()
    assert next(p for p in launch["posts"] if p["id"] == after["id"])["status"] == "scheduled"

    moved_to = LAUNCH_AT + timedelta(days=5)
    preview = api("POST", f"/v1/media/launches/{launch['id']}/move-preview", json={"launchAt": moved_to.isoformat()})
    assert_media_ok(preview)
    assert preview.json()["posts"] == 3 and preview.json()["days"] == 5
    assert [flag["postId"] for flag in preview.json()["flagged"]] == [day["id"]]

    moved = api("PUT", f"/v1/media/launches/{launch['id']}",
                json={"revision": launch["revision"], "launchAt": moved_to.isoformat()})
    assert_media_ok(moved)
    before = {post["id"]: datetime.fromisoformat(post["at"]) for post in launch["posts"]}
    for post in moved.json()["posts"]:
        assert datetime.fromisoformat(post["at"]) - before[post["id"]] == timedelta(days=5)
    flagged = next(p for p in moved.json()["posts"] if p["id"] == day["id"])
    assert flagged["flags"] == ["Order by 18 December to get it before the holidays."]
    assert flagged["status"] == "draft"
    assert next(p for p in moved.json()["posts"] if p["id"] == after["id"])["status"] == "scheduled"
    with closing(MediaStore()) as store:
        [due] = store.conn.execute("""SELECT q.due_at FROM media_deliveries q JOIN media_calendar_slots s
                                      ON s.draft_id = q.draft_id WHERE s.post_id = ?""", (after["id"],)).fetchall()
    assert datetime.fromisoformat(due[0]) == before[after["id"]] + timedelta(days=5)


def test_a_dated_story_is_offered_and_not_a_launch_dismisses_it(api, media):
    with closing(MediaStore()) as store:
        for key in ("open-day", "tasting"):
            add_story(store, key, f"The {key} is coming.")
            store.conn.execute("UPDATE media_source_items SET published_at = ? WHERE id = ?",
                               ((LAUNCH_AT + timedelta(days=2)).isoformat(), key))
        add_story(store, "old-news", "Already happened.")
        store.conn.execute("UPDATE media_source_items SET published_at = ? WHERE id = 'old-news'",
                           ((LAUNCH_AT - timedelta(days=9)).isoformat(),))

    offers = api("GET", "/v1/media/today").json()["launchOffers"]
    assert [offer["id"] for offer in offers] == ["open-day", "tasting"]
    assert api("GET", "/v1/media/launches").json()["launches"] == []

    dismissed = api("POST", "/v1/media/launch-offers/open-day", json={"decision": "dismissed"})
    assert_media_ok(dismissed)
    assert [offer["id"] for offer in dismissed.json()["offers"]] == ["tasting"]
    set_up = make(api, offerId="tasting", name="Tasting")
    assert set_up["origin"] == "offer"
    body = {"name": "Again", "launchAt": LAUNCH_AT.isoformat(), "hold": "none"}
    for offer in ("tasting", "open-day"):    # set up twice, and set up after Not a launch
        assert api("POST", "/v1/media/launches", json={**body, "offerId": offer}).status_code == 409
    assert api("GET", "/v1/media/today").json()["launchOffers"] == []
    assert [launch["name"] for launch in api("GET", "/v1/media/launches").json()["launches"]] == ["Tasting"]


class LivePage:
    def __init__(self):
        self.live = False
        self.asked = []

    def is_live(self, url):
        self.asked.append(url)
        return self.live


@pytest.mark.parametrize("hold", [
    "page",
    pytest.param("time", marks=pytest.mark.variant(
        "A timed hold must keep day-of posts waiting until the saved timestamp without probing for a page.")),
    pytest.param("none", marks=pytest.mark.variant(
        "Approving a launch with no hold must schedule its day-of posts without waiting for a runner pass.")),
])
def test_each_hold_mode_releases_posts_when_it_should(api, media, hold):
    fields = {"page": {"pageUrl": "fernhill.coffee/winter-blend"},
              "time": {"holdUntil": (LAUNCH_AT - timedelta(hours=1)).isoformat()}, "none": {}}[hold]
    launch = make(api, hold=hold, **fields)
    day = next(post for post in launch["posts"] if post["phase"] == "day")
    eve = next(post for post in launch["posts"] if post["phase"] == "before")
    api("POST", f"/v1/media/launches/{launch['id']}/posts/{eve['id']}/approve")
    launch = api("POST", f"/v1/media/launches/{launch['id']}/posts/{day['id']}/approve").json()
    status = {post["id"]: post["status"] for post in launch["posts"]}
    assert status[eve["id"]] == "scheduled"     # the hold covers the day and after, not a teaser
    assert status[day["id"]] == ("scheduled" if hold == "none" else "waiting")

    page = LivePage()
    with closing(MediaStore()) as store:
        made_launches.run(store, Clock(), page_check=page)      # page not live, time not reached
        assert made_launches.get(store, launch["id"], Clock())["posts"][1]["status"] == status[day["id"]]
        page.live = True
        later = At(LAUNCH_AT)
        made_launches.run(store, At(Clock().now() + timedelta(minutes=5)), page_check=page)  # page: not due a look yet
        assert len(page.asked) == (1 if hold == "page" else 0)
        made_launches.run(store, later, page_check=page)
        shown = made_launches.get(store, launch["id"], later)
    assert {post["id"]: post["status"] for post in shown["posts"]}[day["id"]] == "scheduled"
    assert shown["holding"] is False


@pytest.mark.variant("Sending one held post early must leave the launch's other approved posts waiting.")
def test_send_now_releases_one_post_past_the_hold(api, media):
    launch = make(api, hold="page", pageUrl="fernhill.coffee/winter-blend")
    day, after = (next(p for p in launch["posts"] if p["phase"] == phase) for phase in ("day", "after"))
    for post in (day, after):
        api("POST", f"/v1/media/launches/{launch['id']}/posts/{post['id']}/approve")
    sent = api("POST", f"/v1/media/launches/{launch['id']}/posts/{day['id']}/send-now")
    assert_media_ok(sent)
    status = {post["id"]: post for post in sent.json()["posts"]}
    assert status[day["id"]]["status"] == "scheduled" and status[after["id"]]["status"] == "waiting"
    assert datetime.fromisoformat(status[day["id"]]["at"]) == Clock().now()


def test_editing_launch_destinations_replaces_unsent_slots_and_deliveries(api, media):
    with closing(MediaStore()) as store:
        add_account(store, Platform.BLUESKY)
        linkedin = add_account(store, Platform.LINKEDIN)
    launch = make(api, networks=["x"])
    day = next(post for post in launch["posts"] if post["phase"] == "day")
    path = f"/v1/media/launches/{launch['id']}"
    assert_media_ok(api("PUT", f"/v1/media/calendar/drafts/{day['id']}", json={
        "text": day["text"], "revision": day["revision"], "status": "draft", "date": LAUNCH_AT.date().isoformat(),
        "slots": [{"accountId": account, "dueAt": day["at"]} for account in ("x", linkedin.id)],
    }))
    assert_media_ok(api("POST", f"{path}/posts/{day['id']}/approve"))

    edited = api("PUT", path, json={"revision": launch["revision"], "networks": ["bluesky"]})
    assert_media_ok(edited)
    for post in edited.json()["posts"]:
        assert set(post["platforms"]) == ({"bluesky", "linkedin"} if post["id"] == day["id"] else {"bluesky"})
    with closing(MediaStore()) as store:
        active = store.conn.execute("SELECT account_id FROM media_deliveries WHERE state IN ('scheduled', 'deferred')")
        assert sorted(row["account_id"] for row in active) == ["bluesky", linkedin.id]


@pytest.mark.parametrize("remaining", [
    pytest.param(True, marks=pytest.mark.variant(
        "Losing one destination must still release the post once for the connected destination.")),
    pytest.param(False, marks=pytest.mark.variant(
        "losing every destination must clear the approval without recording a release")),
])
def test_releasing_a_held_launch_post_drops_disconnected_slots(api, media, remaining):
    with closing(MediaStore()) as store:
        if remaining:
            add_account(store, Platform.BLUESKY)
    launch = make(api, networks=["x", "bluesky"], hold="time", holdUntil=LAUNCH_AT.isoformat())
    day = next(post for post in launch["posts"] if post["phase"] == "day")
    assert_media_ok(api("POST", f"/v1/media/launches/{launch['id']}/posts/{day['id']}/approve"))

    with closing(MediaStore()) as store:
        store.conn.execute("UPDATE media_accounts SET disconnected = 1 WHERE id = 'x'")
        assert made_launches.release_due(store, At(LAUNCH_AT)) == ([day["id"]] if remaining else [])
        assert made_launches.release_due(store, At(LAUNCH_AT)) == []
        shown = next(post for post in made_launches.get(store, launch["id"], At(LAUNCH_AT))["posts"]
                     if post["id"] == day["id"])
        assert (shown["status"], shown["platforms"]) == (("scheduled", ["bluesky"]) if remaining else ("draft", []))


@pytest.mark.variant("A source rule's refusal must not pass for a concurrent save, which leaves the post approved.")
def test_a_held_launch_post_its_source_refuses_loses_its_approval(api, media, monkeypatch):
    launch = make(api, networks=["x"], hold="time", holdUntil=LAUNCH_AT.isoformat())
    day = next(post for post in launch["posts"] if post["phase"] == "day")
    assert_media_ok(api("POST", f"/v1/media/launches/{launch['id']}/posts/{day['id']}/approve"))
    monkeypatch.setattr(queue, "source_problems", lambda *args: ("The source rule changed.",))

    with closing(MediaStore()) as store:
        assert made_launches.release_due(store, At(LAUNCH_AT)) == []
        assert store.conn.execute("SELECT approved_at FROM media_launch_posts WHERE post_id = ?",
                                  (day["id"],)).fetchone()[0] is None


@pytest.mark.variant(
    "Moving a paced post must store the new requested time independently of the delivery's existing due time."
)
def test_moving_a_paced_launch_post_sets_the_requested_time(api, media):
    launch = make(api, networks=["x"])
    day = next(post for post in launch["posts"] if post["phase"] == "day")
    path = f"/v1/media/launches/{launch['id']}/posts/{day['id']}"
    assert_media_ok(api("POST", f"{path}/approve"))
    with closing(MediaStore()) as store:
        store.conn.execute("UPDATE media_deliveries SET due_at = ?", ((LAUNCH_AT + timedelta(hours=2)).isoformat(),))
    at = LAUNCH_AT + timedelta(days=2)
    assert_media_ok(api("POST", f"{path}/move", json={"at": at.isoformat(), "keepLines": True}))
    with closing(MediaStore()) as store:
        [slot] = store.conn.execute("SELECT requested_at FROM media_calendar_slots WHERE post_id = ?", (day["id"],))
        assert datetime.fromisoformat(slot["requested_at"]) == at


def test_approving_a_held_launch_post_validates_copy_before_it_waits(api, media):
    launch = make(api, networks=["x"], hold="time", holdUntil=LAUNCH_AT.isoformat(),
                  about="This is a long sentence " + "with many words " * 25)
    day = next(post for post in launch["posts"] if post["phase"] == "day")
    path = f"/v1/media/launches/{launch['id']}"
    assert api("POST", f"{path}/posts/{day['id']}/approve").status_code == 400
    shown = next(post for post in api("GET", path).json()["posts"] if post["id"] == day["id"])
    assert shown["status"] == "draft"


def test_a_sentence_is_read_back_before_anything_changes(api, media, monkeypatch):
    launch = make(api)
    said = []

    class Reader:
        def read(self, sentence, now, launches):
            said.append((sentence, [entry["id"] for entry in launches]))
            if "Friday" in sentence:
                return {"kind": "change", "launchId": launch["id"],
                        "changes": {"launchAt": (LAUNCH_AT + timedelta(days=1)).isoformat()}}
            return {"kind": "new", "name": "Spring Blend", "launchAt": "2027-03-04T09:00:00+00:00",
                    "pageUrl": "fernhill.coffee/spring", "hold": "page"}

    monkeypatch.setattr(routes_media_launch, "READER", Reader())
    new = api("POST", "/v1/media/launches/tell", json={"sentence": "We launch the Spring Blend on 4 March."})
    assert_media_ok(new)
    assert new.json()["kind"] == "new"
    assert new.json()["launch"]["name"] == "Spring Blend" and new.json()["launch"]["hold"] == "page"
    assert new.json()["launch"]["pageUrl"] == "https://fernhill.coffee/spring"

    change = api("POST", "/v1/media/launches/tell", json={"sentence": "We're launching Friday now."})
    assert_media_ok(change)
    assert change.json()["kind"] == "change" and change.json()["preview"]["days"] == 1
    assert said[1] == ("We're launching Friday now.", [launch["id"]])
    launches = api("GET", "/v1/media/launches").json()["launches"]
    assert [(entry["name"], entry["launchAt"]) for entry in launches] == [("Winter Blend", LAUNCH_AT.isoformat())]
    with closing(MediaStore()) as store:
        assert metering.counts(store) == {"launch_sentence": 2}


def test_a_launch_email_is_written_moves_with_the_day_and_waits_for_the_hold(mailchimp):
    store, _ = mailchimp
    clock = Clock()
    accounts.update(store, "mailchimp", {"live": True}, clock)
    add_account(store, Platform.X)
    launch = made_launches.create(store, {
        "name": "Winter Blend", "launchAt": LAUNCH_AT.isoformat(), "about": "Dark chocolate and hazelnut.",
        "hold": "page", "pageUrl": "fernhill.coffee/winter-blend", "networks": ["x", "email"]}, clock,
        email_writer=Newsletter())
    [email] = launch["emails"]
    assert datetime.fromisoformat(email["at"]) == LAUNCH_AT
    assert any("Winter Blend" in block.get("text", "") for block in delivery.project(store, get_email(store, email["id"]))["blocks"])

    moved_to = LAUNCH_AT + timedelta(days=1)
    launch = made_launches.update(store, launch["id"], {"revision": launch["revision"], "launchAt": moved_to.isoformat()},
                                  clock)
    assert datetime.fromisoformat(launch["emails"][0]["at"]) == moved_to
    day = next(post for post in launch["posts"] if post["phase"] == "day")
    made_launches.approve(store, launch["id"], day["id"], clock)
    waiting = get_email(store, email["id"])
    assert waiting.state is DraftState.AWAITING_APPROVAL       # held with its post
    with pytest.raises(DraftConflict):
        delivery.decide(store, email["id"], {"action": "approve", "revision": waiting.revision}, clock)

    made_launches.page_live(store, launch["id"], clock)
    released = get_email(store, email["id"])
    assert (released.state, released.delivery_state) == (DraftState.SCHEDULED, "queued")
    assert datetime.fromisoformat(released.due_at) == moved_to


def _queued(post_id):
    with closing(MediaStore()) as store:
        return store.conn.execute("SELECT COUNT(*) FROM media_calendar_slots WHERE post_id = ? AND draft_id IS NOT NULL",
                                  (post_id,)).fetchone()[0]


def test_a_hold_set_after_approval_takes_queued_posts_back_and_a_new_page_is_checked_afresh(api, media):
    launch = make(api)
    day = next(post for post in launch["posts"] if post["phase"] == "day")
    launch = api("POST", f"/v1/media/launches/{launch['id']}/posts/{day['id']}/approve").json()
    assert _queued(day["id"]) == 1

    held = api("PUT", f"/v1/media/launches/{launch['id']}", json={
        "revision": launch["revision"], "hold": "page", "pageUrl": "fernhill.coffee/old"}).json()
    assert {p["id"]: p["status"] for p in held["posts"]}[day["id"]] == "waiting" and _queued(day["id"]) == 0

    class ChangesMidCheck:
        """The person changes the address while the old one is being looked at, and the old one answers live."""
        def is_live(self, url):
            current = api("GET", f"/v1/media/launches/{launch['id']}").json()
            api("PUT", f"/v1/media/launches/{launch['id']}", json={
                "revision": current["revision"], "pageUrl": "fernhill.coffee/new"})
            return True

    with closing(MediaStore()) as store:
        made_launches.run(store, Clock(), page_check=ChangesMidCheck())
        shown = made_launches.get(store, launch["id"], Clock())
    assert shown["pageUrl"] == "https://fernhill.coffee/new" and shown["pageLive"] is False
    assert {p["id"]: p["status"] for p in shown["posts"]}[day["id"]] == "waiting" and _queued(day["id"]) == 0


@pytest.mark.parametrize("action", ["move", "end"])
def test_a_launch_change_that_fails_part_way_changes_nothing(api, media, monkeypatch, action):
    launch = make(api)
    day, after = (next(p for p in launch["posts"] if p["phase"] == phase) for phase in ("day", "after"))
    launch = api("POST", f"/v1/media/launches/{launch['id']}/posts/{after['id']}/approve").json()
    real, calls = made_launches._resave, []

    def fails_second(store, post_id, *args, **kwargs):
        calls.append(post_id)
        if len(calls) == 2:
            raise ServiceError("conflict", "someone saved it", 409)
        return real(store, post_id, *args, **kwargs)

    monkeypatch.setattr(made_launches, "_resave", fails_second)
    body = ({"revision": launch["revision"], "launchAt": (LAUNCH_AT + timedelta(days=2)).isoformat(), "keepLines": True}
            if action == "move" else {"revision": launch["revision"], "choice": "drafts"})
    failed = api(*(("PUT", f"/v1/media/launches/{launch['id']}") if action == "move"
                   else ("POST", f"/v1/media/launches/{launch['id']}/end")), json=body)
    assert failed.status_code == 409 and len(calls) == 2
    after_all = api("GET", f"/v1/media/launches/{launch['id']}").json()
    assert after_all == launch
    assert _queued(after["id"]) == 1
    monkeypatch.setattr(made_launches, "_resave", real)
    if action == "end":
        assert_media_ok(api("POST", f"/v1/media/launches/{launch['id']}/end", json=body))


def test_a_post_unapproved_while_a_release_is_on_its_way_stays_unapproved(api, media, monkeypatch):
    launch = make(api, hold="page", pageUrl="fernhill.coffee/winter-blend")
    day = next(post for post in launch["posts"] if post["phase"] == "day")
    api("POST", f"/v1/media/launches/{launch['id']}/posts/{day['id']}/approve")
    real, picked = made_launches._links, []

    def unapproved_after_picking(conn, launch_id):
        rows = real(conn, launch_id)
        if not picked:
            # The person withdraws the approval after the release picked the post and before it saves it.
            picked.append(launch_id)
            conn.execute("UPDATE media_launch_posts SET approved_at = NULL WHERE post_id = ?", (day["id"],))
        return rows

    monkeypatch.setattr(made_launches, "_links", unapproved_after_picking)
    with closing(MediaStore()) as store:
        shown = made_launches.page_live(store, launch["id"], Clock())
    assert {p["id"]: p["status"] for p in shown["posts"]}[day["id"]] == "draft" and _queued(day["id"]) == 0


@pytest.mark.variant("Moving one approved post across days must return its relative-date copy to draft for review.")
def test_a_post_moved_to_another_day_on_its_own_comes_back_when_it_names_a_day(api, media):
    launch = make(api)
    eve = next(post for post in launch["posts"] if post["phase"] == "before")
    api("POST", f"/v1/media/launches/{launch['id']}/posts/{eve['id']}/approve")
    earlier = datetime.fromisoformat(eve["at"]) - timedelta(days=1)
    moved = api("POST", f"/v1/media/launches/{launch['id']}/posts/{eve['id']}/move", json={"at": earlier.isoformat()})
    assert_media_ok(moved)
    post = next(p for p in moved.json()["posts"] if p["id"] == eve["id"])
    assert post["flags"] == ["Tomorrow: Winter Blend."] and post["status"] == "draft"
    assert datetime.fromisoformat(post["at"]) == earlier


@pytest.mark.parametrize(("line", "old"), [
    pytest.param("Out Thu, 9am.", LAUNCH_AT, marks=pytest.mark.variant(
        "An abbreviated Thursday followed by a comma and time must be flagged when it names the old day.")),
    pytest.param("Order by 18/12 for Christmas.", LAUNCH_AT,
                 marks=pytest.mark.variant("numeric dates, not only month names")),
    pytest.param("Doors open 2026-12-17.", LAUNCH_AT, marks=pytest.mark.variant("ISO dates")),
    pytest.param("Out Wed.", LAUNCH_AT - timedelta(days=1), marks=pytest.mark.variant(
        "The literal Wed abbreviation must be flagged at sentence end when Wednesday was the old planned day.")),
])
def test_a_launch_move_flags_short_weekdays_and_numeric_dates(line, old):
    assert made_launches._stale_lines(f"Something new. {line}", old, old + timedelta(days=1)) == [line]


def _launch_email(store, clock, subject="What shipped", **fields):
    accounts.update(store, "mailchimp", {"live": True}, clock)
    return made_launches.create(store, {
        "name": "Winter Blend", "launchAt": LAUNCH_AT.isoformat(), "about": "Dark chocolate and hazelnut.",
        "hold": "none", **fields}, clock, email_writer=Newsletter(subject=subject))


@pytest.mark.parametrize("hold", [
    pytest.param("time", marks=pytest.mark.variant(
        "Moving an approved held email must change its plan without putting it in the delivery queue.")),
    pytest.param("none", marks=pytest.mark.variant(
        "moving a queued version must update the delivery time as well as the plan")),
])
def test_moving_a_launch_post_moves_its_email_plan_and_queue(mailchimp, hold):
    store, _ = mailchimp
    clock = Clock()
    fields = {"holdUntil": LAUNCH_AT.isoformat()} if hold == "time" else {}
    launch = _launch_email(store, clock, networks=["email"], hold=hold, **fields)
    version = launch["emails"][0]
    made_launches.approve(store, launch["id"], version["postId"], clock)

    at = LAUNCH_AT + timedelta(days=2)
    moved = made_launches.move_post(store, launch["id"], version["postId"], {"at": at.isoformat()}, clock)
    post = next(post for post in moved["posts"] if post["id"] == version["postId"])
    assert post["status"] == ("waiting" if hold == "time" else "scheduled")
    email = get_email(store, version["id"])
    assert datetime.fromisoformat(email.at) == at
    assert (datetime.fromisoformat(email.due_at) if email.due_at else None) == (at if hold == "none" else None)


@pytest.mark.parametrize("hold", [
    pytest.param("time", marks=pytest.mark.variant(
        "Send now must queue an approved email for early delivery even while its timed hold is active.")),
    pytest.param("none", marks=pytest.mark.variant(
        "send now must also move a delivery already in the email queue")),
])
def test_sending_a_launch_post_now_advances_its_email(mailchimp, hold):
    store, _ = mailchimp
    clock = Clock()
    fields = {"holdUntil": LAUNCH_AT.isoformat()} if hold == "time" else {}
    launch = _launch_email(store, clock, networks=["email"], hold=hold, **fields)
    version = launch["emails"][0]
    made_launches.approve(store, launch["id"], version["postId"], clock)

    made_launches.send_now(store, launch["id"], version["postId"], clock)
    email = get_email(store, version["id"])
    assert email.delivery_state == "queued"
    assert datetime.fromisoformat(email.due_at) == datetime.fromisoformat(email.at) == clock.now() + timedelta(minutes=1)


def test_removing_email_from_launch_destinations_withdraws_the_queued_email(mailchimp):
    store, _ = mailchimp
    clock = Clock()
    launch = _launch_email(store, clock, networks=["email"])
    version = launch["emails"][0]
    made_launches.approve(store, launch["id"], version["postId"], clock)

    edited = made_launches.update(store, launch["id"], {"revision": launch["revision"], "networks": []}, clock)
    assert edited["emails"] == []
    email = get_email(store, version["id"])
    assert (email.state, email.due_at) == (DraftState.SKIPPED, None)


@pytest.mark.variant(
    "Adding email after a post moves must draft for the post's current time instead of the original launch date."
)
def test_adding_email_to_launch_destinations_drafts_a_version_at_the_post_time(api, media, mailchimp, monkeypatch):
    store, _ = mailchimp
    clock = Clock()
    launch = _launch_email(store, clock, networks=[])
    day = next(post for post in launch["posts"] if post["phase"] == "day")
    at = LAUNCH_AT + timedelta(days=2)
    moved = made_launches.move_post(store, launch["id"], day["id"], {"at": at.isoformat()}, clock)

    monkeypatch.setattr(routes_media_email, "_writer", lambda store: Newsletter())
    edited = api("PUT", f"/v1/media/launches/{launch['id']}",
                 json={"revision": moved["revision"], "networks": ["email"]})
    assert_media_ok(edited)
    [email] = edited.json()["emails"]
    assert email["postId"] == day["id"] and datetime.fromisoformat(email["at"]) == at


@pytest.mark.variant("A prior approval for social posts must not authorize email added during a hold.")
def test_adding_email_to_an_approved_held_launch_requires_fresh_approval(mailchimp):
    store, _ = mailchimp
    clock = Clock()
    add_account(store, Platform.X)
    launch = _launch_email(store, clock, networks=["x"], hold="time", holdUntil=LAUNCH_AT.isoformat())
    day = next(post for post in launch["posts"] if post["phase"] == "day")
    approved = made_launches.approve(store, launch["id"], day["id"], clock)
    assert next(post["status"] for post in approved["posts"] if post["id"] == day["id"]) == "waiting"

    edited = made_launches.update(store, launch["id"], {"revision": approved["revision"], "networks": ["x", "email"]},
                                 clock, email_writer=Newsletter())
    [version] = edited["emails"]
    released = made_launches.release_due(store, At(LAUNCH_AT))
    email = get_email(store, version["id"])
    assert (email.state, email.due_at) == (DraftState.AWAITING_APPROVAL, None)
    assert released == []
    made_launches.approve(store, launch["id"], day["id"], At(LAUNCH_AT))
    assert get_email(store, version["id"]).delivery_state == "queued"


def test_moving_a_launch_post_leaves_an_in_flight_email_untouched(mailchimp):
    store, _ = mailchimp
    clock = Clock()
    launch = _launch_email(store, clock, networks=["email"])
    version = launch["emails"][0]
    made_launches.approve(store, launch["id"], version["postId"], clock)
    store.conn.execute("UPDATE media_email_drafts SET state = 'approved', delivery_state = 'sending' WHERE id = ?",
                       (version["id"],))

    with pytest.raises(ServiceError) as blocked:
        made_launches.move_post(store, launch["id"], version["postId"],
                                {"at": (LAUNCH_AT + timedelta(days=1)).isoformat()}, clock)
    assert blocked.value.http_status == 409
    email = get_email(store, version["id"])
    assert email.delivery_state == "sending" and datetime.fromisoformat(email.due_at) == LAUNCH_AT


@pytest.mark.variant(
    "Ending a mixed launch must withdraw unsent social deliveries even when its email is already sent."
)
def test_ending_a_launch_with_a_sent_email_withdraws_its_pending_social_delivery(mailchimp):
    store, _ = mailchimp
    clock = Clock()
    add_account(store, Platform.X)
    launch = _launch_email(store, clock, networks=["x", "email"])
    [version] = launch["emails"]
    approved = made_launches.approve(store, launch["id"], version["postId"], clock)
    store.conn.execute("UPDATE media_email_drafts SET state = 'sent', delivery_state = 'sent' WHERE id = ?",
                       (version["id"],))

    made_launches.end(store, launch["id"], {"revision": approved["revision"], "choice": "drafts"}, clock)
    active = store.conn.execute("SELECT id FROM media_deliveries WHERE state IN ('scheduled', 'deferred')").fetchall()
    assert active == []
    assert get_email(store, version["id"]).state is DraftState.SENT


def test_independent_launch_email_approval_leaves_social_slots_in_draft(mailchimp):
    store, _ = mailchimp
    clock = Clock()
    add_account(store, Platform.X)
    launch = _launch_email(store, clock, networks=["x", "email"])
    [version] = launch["emails"]
    draft = get_email(store, version["id"])
    delivery.decide(store, draft.id, {"action": "approve", "revision": draft.revision}, clock)
    shown = made_launches.get(store, launch["id"], clock)
    post = next(post for post in shown["posts"] if post["id"] == version["postId"])
    assert (post["status"], post["locked"]) == ("draft", False)

    store.conn.execute("UPDATE media_email_drafts SET state = 'sent', delivery_state = 'sent' WHERE id = ?",
                       (version["id"],))
    shown = made_launches.approve(store, launch["id"], version["postId"], clock)
    post = next(post for post in shown["posts"] if post["id"] == version["postId"])
    assert (post["status"], post["locked"]) == ("scheduled", False)

    store.conn.execute(
        "UPDATE media_deliveries SET state = 'sent', dry_run = 1 WHERE draft_id IN "
        "(SELECT draft_id FROM media_calendar_slots WHERE post_id = ?)", (post["id"],),
    )
    shown = made_launches.get(store, launch["id"], clock)
    post = next(post for post in shown["posts"] if post["id"] == version["postId"])
    assert post["status"] == "sent"


@pytest.mark.variant("Selecting an unavailable email destination must not invalidate an existing social approval.")
def test_selecting_email_without_a_connected_account_keeps_the_social_approval(api, media):
    launch = make(api, networks=["x"], hold="time", holdUntil=LAUNCH_AT.isoformat())
    day = next(post for post in launch["posts"] if post["phase"] == "day")
    path = f"/v1/media/launches/{launch['id']}"
    assert_media_ok(api("POST", f"{path}/posts/{day['id']}/approve"))

    edited = api("PUT", path, json={"revision": launch["revision"], "networks": ["x", "email"]})
    assert_media_ok(edited)
    post = next(post for post in edited.json()["posts"] if post["id"] == day["id"])
    assert post["status"] == "waiting"


@pytest.mark.variant("A late hold release must queue an email-only launch once at a future delivery time.")
def test_an_email_only_launch_is_approved_under_its_hold_and_goes_when_the_hold_clears_late(mailchimp):
    store, _ = mailchimp
    clock = Clock()
    late = LAUNCH_AT + timedelta(hours=2)
    launch = _launch_email(store, clock, networks=["email"], hold="time",
                           holdUntil=(LAUNCH_AT + timedelta(hours=1)).isoformat())
    day = next(post for post in launch["posts"] if post["phase"] == "day")
    shown = made_launches.approve(store, launch["id"], day["id"], clock)
    assert next(p for p in shown["posts"] if p["id"] == day["id"])["status"] == "waiting"

    assert made_launches.run(store, At(late)) == [day["id"]]
    email = get_email(store, launch["emails"][0]["id"])
    assert (email.state, email.delivery_state) == (DraftState.SCHEDULED, "queued")
    assert datetime.fromisoformat(email.due_at) > late
    assert made_launches.run(store, At(late)) == []        # queued once, not again on the next pass


@pytest.mark.parametrize("move", [
    False,
    pytest.param(True, marks=pytest.mark.variant(
        "Moving an existing social schedule cannot approve its email for a different account.")),
], ids=["email-only-pass", "mixed-launch-move"])
def test_launch_does_not_approve_an_email_for_the_replacement_account(mailchimp, move):
    store, transport = mailchimp
    clock = Clock()
    if move:
        account = add_account(store, Platform.X)
        store.write_setting("dry_run", "0")
        store.conn.execute("UPDATE media_accounts SET dry_run = 0 WHERE id = ?", (account.id,))
    launch = _launch_email(store, clock, networks=["x", "email"] if move else ["email"])
    [version] = launch["emails"]
    approved = made_launches.approve(store, launch["id"], version["postId"], clock)
    old_post = next(post for post in approved["posts"] if post["id"] == version["postId"])
    assert get_email(store, version["id"]).delivery_state == "queued"

    accounts.connect(store, "mailchimp", MC_KEY.replace("-us21", "-us22"), clock)
    if not move:
        until = LAUNCH_AT - timedelta(hours=1)
        launch = made_launches.get(store, launch["id"], clock)
        made_launches.update(store, launch["id"], {
            "revision": launch["revision"], "hold": "time", "holdUntil": until.isoformat(),
        }, clock)
        with pytest.raises(ServiceError) as missing_audience:
            made_launches.approve(store, launch["id"], version["postId"], clock)
        assert missing_audience.value.http_status == 409
        clock = At(until)
    accounts.update(store, "mailchimp", {
        "audienceId": "L1", "audienceName": "New readers", "senderName": "Acme",
        "senderEmail": "news@acme.test", "live": True,
    }, clock)
    if move:
        with pytest.raises(ServiceError) as stale:
            made_launches.approve(store, launch["id"], version["postId"], clock, revision=old_post["revision"])
        assert stale.value.http_status == 409
        draft = get_email(store, version["id"])
        email_at = LAUNCH_AT + timedelta(hours=1)
        delivery.decide(store, draft.id, {"action": "plan", "revision": draft.revision, "at": email_at.isoformat()}, clock)
        moved = made_launches.move_post(store, launch["id"], version["postId"], {"at": LAUNCH_AT.isoformat()}, clock)
        assert next(post for post in moved["posts"] if post["id"] == version["postId"])["status"] == "scheduled"
        clock = At(LAUNCH_AT)
        adapter = XAdapter(FakeHttp(HttpResponse(201, {"data": {"id": "123"}})), dry_run=False)
        [receipt] = queue.send_due(store, clock, {account.id: adapter})
        assert receipt.remote_id == "123"
    else:
        made_launches.run(store, clock)
    delivery.reconcile(store, At(LAUNCH_AT + timedelta(minutes=5)))
    assert get_email(store, version["id"]).state is DraftState.AWAITING_APPROVAL
    assert not transport.calls("POST", "/actions/send")
    shown = made_launches.get(store, launch["id"], clock)
    current = next(post for post in shown["posts"] if post["id"] == version["postId"])
    if move:
        assert current["status"] == "sent"
        draft = get_email(store, version["id"])
        delivery.decide(store, draft.id, {"action": "approve", "revision": draft.revision}, clock)
    else:
        made_launches.approve(store, launch["id"], version["postId"], clock, revision=current["revision"])
    assert get_email(store, version["id"]).delivery_state == "queued"


@pytest.mark.parametrize("social", [
    pytest.param(False, marks=pytest.mark.variant(
        "Approving an already approved post again during its hold must count, or its email silently never goes out.")),
    pytest.param(True, marks=pytest.mark.variant(
        "A held launch with social slots also needs fresh consent for its replacement email account.")),
], ids=["email-only", "with-social"])
def test_held_launch_can_approve_email_for_the_replacement_account(mailchimp, social):
    store, transport = mailchimp
    clock = Clock()
    if social:
        add_account(store, Platform.X)
    launch = _launch_email(store, clock, networks=["x", "email"] if social else ["email"],
                           hold="time", holdUntil=LAUNCH_AT.isoformat())
    [version] = launch["emails"]
    post_id = version["postId"]
    if not social:
        made_launches.approve(store, launch["id"], post_id, clock)
    accounts.connect(store, "mailchimp", MC_KEY.replace("-us21", "-us22"), clock)

    shown = made_launches.get(store, launch["id"], clock)
    post = next(post for post in shown["posts"] if post["id"] == post_id)
    with pytest.raises(ServiceError) as missing_audience:
        made_launches.approve(store, launch["id"], post_id, clock, revision=post["revision"])
    assert missing_audience.value.http_status == 409
    assert post["status"] == "draft" and not post["locked"]

    accounts.update(store, "mailchimp", {
        "audienceId": "L1", "audienceName": "New readers", "senderName": "Acme",
        "senderEmail": "news@acme.test", "live": True,
    }, clock)
    waiting = made_launches.approve(store, launch["id"], post_id, clock, revision=post["revision"])
    assert next(post for post in waiting["posts"] if post["id"] == post_id)["status"] == "waiting"
    assert get_email(store, version["id"]).delivery_state is None
    assert post_id in made_launches.run(store, At(LAUNCH_AT))
    assert get_email(store, version["id"]).delivery_state == "queued"
    assert not transport.calls("POST", "/actions/send")


@pytest.mark.variant(
    "A queued email with a stale weekday in its subject must return to approval when the launch date changes."
)
def test_a_launch_move_takes_a_queued_email_back_when_its_words_name_the_old_day(mailchimp):
    store, _ = mailchimp
    clock = Clock()
    launch = _launch_email(store, clock, subject="Winter Blend, out Thursday", networks=["email"])
    day = next(post for post in launch["posts"] if post["phase"] == "day")
    made_launches.approve(store, launch["id"], day["id"], clock)
    email_id = launch["emails"][0]["id"]
    assert get_email(store, email_id).delivery_state == "queued"

    moved_to = (LAUNCH_AT + timedelta(days=1)).isoformat()
    preview = made_launches.preview_move(store, launch["id"], {"launchAt": moved_to}, clock)
    assert {"postId": day["id"], "line": "Winter Blend, out Thursday"} in preview["flagged"]
    launch = made_launches.get(store, launch["id"], clock)
    moved = made_launches.update(store, launch["id"], {"revision": launch["revision"], "launchAt": moved_to}, clock)
    assert next(p for p in moved["posts"] if p["id"] == day["id"])["status"] == "draft"
    assert get_email(store, email_id).state is DraftState.AWAITING_APPROVAL


@pytest.mark.variant(
    "Adding a hold after email approval must withdraw the pending send and queue it again only after release."
)
def test_a_hold_set_on_an_approved_email_only_launch_takes_its_email_back_until_it_clears(mailchimp):
    store, _ = mailchimp
    clock = Clock()
    launch = _launch_email(store, clock, networks=["email"])
    day = next(post for post in launch["posts"] if post["phase"] == "day")
    launch = made_launches.approve(store, launch["id"], day["id"], clock)
    email_id = launch["emails"][0]["id"]
    assert get_email(store, email_id).delivery_state == "queued"

    until = LAUNCH_AT - timedelta(hours=1)
    held = made_launches.update(store, launch["id"], {"revision": launch["revision"], "hold": "time",
                                                      "holdUntil": until.isoformat()}, clock)
    assert next(p for p in held["posts"] if p["id"] == day["id"])["status"] == "waiting"
    assert get_email(store, email_id).state is DraftState.AWAITING_APPROVAL

    made_launches.run(store, At(until))
    released = get_email(store, email_id)
    assert (released.state, released.delivery_state) == (DraftState.SCHEDULED, "queued")
    assert datetime.fromisoformat(released.due_at) == LAUNCH_AT


@pytest.mark.parametrize("path", [
    pytest.param("/v1/media/launches", marks=pytest.mark.variant(
        "Creating a launch from prose needs the server's model request budget on the create route.")),
    pytest.param("/v1/media/launches/tell", marks=pytest.mark.variant(
        "each model-backed launch path is listed on its own; one can be left out")),
])
def test_launch_requests_that_ask_the_model_get_the_model_time_on_the_server(api, monkeypatch, path):
    asked = []

    class Server:
        revision = "connected"

        def request(self, method, path, query, body, content_type, output, *, model_backed=False):
            asked.append((method, path, model_backed))
            output.write(b"{}")
            output.seek(0)
            return 200, "application/json"

    marker = routes_media_support.settings.server_session_path()
    marker.parent.mkdir(parents=True, exist_ok=True)
    routes_media_support.private_file.write_text(marker, Server.revision)
    monkeypatch.setattr(routes_media_support.MediaServerClient, "connected", staticmethod(Server))
    response = api("POST", path, params={"_media_source": "server-if-connected"}, json={"sentence": "Out Thursday."})
    assert response.status_code == 200
    assert asked == [("POST", path.removeprefix("/v1"), True)]


@pytest.mark.variant("The email is queued before the social posts, on a path of its own that must refuse the same way.")
def test_a_held_launch_email_its_source_refuses_loses_the_approval(mailchimp):
    store, _ = mailchimp
    clock = Clock()
    add_account(store, Platform.X)
    launch = _launch_email(store, clock, networks=["x", "email"], hold="time", holdUntil=LAUNCH_AT.isoformat())
    day = next(post for post in launch["posts"] if post["phase"] == "day")
    made_launches.approve(store, launch["id"], day["id"], clock)
    # drafted from a source that is no longer there to be quoted
    store.conn.execute("UPDATE media_calendar_posts SET details_json = json_set(details_json, "
                       "'$.sourceItemIds', json('[\"gone\"]'), '$.sourceRules', json('{\"gone\": null}')) WHERE id = ?",
                       (day["id"],))

    assert made_launches.release_due(store, At(LAUNCH_AT)) == []
    assert store.conn.execute("SELECT approved_at FROM media_launch_posts WHERE post_id = ?",
                              (day["id"],)).fetchone()[0] is None
