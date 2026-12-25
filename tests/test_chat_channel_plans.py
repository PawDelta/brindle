import pytest
from starlette.applications import Starlette
from starlette.testclient import TestClient
from test_chat_link import FakeApi
from test_routes_chat import signed_in

from brindle.daemon.routes_chat import CHAT_ROUTES
from brindle.pro import chat_link

CONV = "a" * 32
CHANNEL = f"/v1/chat/conversations/{CONV}"
TEAM = {"id": "search", "name": "Search"}
OPEN = {"id": "a", "title": "Open plan", "stage": "building", "can_open": True}
TITLE = {"id": "b", "title": "Title only", "can_open": False}


class PlanApi(FakeApi):
    members_for_channel = chat_link.ChatApi.members
    plans = chat_link.ChatApi.plans

    def __init__(self, legacy):
        super().__init__(convs={CONV: []})
        self.legacy = legacy

    def _call(self, method, path):
        plans = f"/conversations/{CONV}/plans"
        if path == f"/conversations/{CONV}/members":
            return {"members": [], **({} if self.legacy else {"teams": [TEAM]})}
        if path == plans:
            if self.legacy:
                raise chat_link.ChatError(404, "http_404")
            return {"plans": [OPEN], "more": True}
        if path == f"{plans}?after=a":
            return {"plans": [{**TITLE, "stage": "approved", "extra": "private"}], "more": False}
        raise AssertionError(path)


@pytest.mark.parametrize("legacy", [False, True], ids=["paged", "old-server"])
def test_channel_plans(db, monkeypatch, legacy):
    api = PlanApi(legacy)
    signed_in(monkeypatch, api)
    monkeypatch.setattr(api, "members", api.members_for_channel)
    with TestClient(Starlette(routes=CHAT_ROUTES)) as client:
        roster = client.get(f"{CHANNEL}/members")
        assert roster.status_code == 200
        assert roster.json().get("teams") == (None if legacy else [TEAM])
        listing = client.get(f"{CHANNEL}/plans")
        assert listing.status_code == 200
        assert listing.json() == {"plans": [] if legacy else [OPEN, TITLE]}


def test_channel_plans_discards_pages_after_membership_changes(db, monkeypatch):
    api = PlanApi(legacy=False)
    link = signed_in(monkeypatch, api)
    call = api._call

    def leave_during_last_page(method, path):
        page = call(method, path)
        if not page["more"]:
            link._moved_on(CONV)
        return page

    monkeypatch.setattr(api, "_call", leave_during_last_page)
    with TestClient(Starlette(routes=CHAT_ROUTES)) as client:
        listing = client.get(f"{CHANNEL}/plans")
        assert listing.status_code == 403
        assert listing.json()["error"]["code"] == "not_a_member"


@pytest.mark.variant("A cached channel must list its plans before the link has loaded its members")
def test_channel_plans_reads_a_cached_channel_before_bootstrap(db, monkeypatch):
    api = PlanApi(legacy=False)
    link = signed_in(monkeypatch, api)
    link.members.clear()

    with TestClient(Starlette(routes=CHAT_ROUTES)) as client:
        listing = client.get(f"{CHANNEL}/plans")
        assert listing.status_code == 200
        assert listing.json() == {"plans": [OPEN, TITLE]}
