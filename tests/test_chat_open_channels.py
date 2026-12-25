"""Discover and join open Team chat channels through the daemon."""

import pytest
from starlette.applications import Starlette
from starlette.testclient import TestClient
from test_chat_link import FakeApi, message
from test_routes_chat import signed_in

from brindle import chat_cache
from brindle.daemon.routes_chat import CHAT_ROUTES
from brindle.pro import chat_link

OPEN = "a" * 32
PRIVATE = "b" * 32
ARCHIVED = "c" * 32
CHANNELS = "/v1/chat/conversations"


class ChannelApi(FakeApi):
    def __init__(self):
        super().__init__(convs={OPEN: [message(OPEN, 1, "history")], PRIVATE: []})
        self.members.clear()
        self.convs = {
            OPEN: {"visibility": "open", "name": "Engineering", "topic": "Builds", "head": 1},
            PRIVATE: {"visibility": "private", "name": "Private"},
            ARCHIVED: {"visibility": "open", "name": "Archived", "topic": "Old builds", "state": "archived"},
        }

    def open_channels(self):
        return {"conversations": [{"conv": conv, "type": "channel", **row}
                                  for conv, row in self.convs.items()
                                  if row["visibility"] == "open" and conv not in self.members]}

    def add_member(self, conv, add):
        if conv == PRIVATE:
            raise chat_link.ChatError(404, "not_found")
        if self.members.get(conv):
            return {"added": [], "already": [self.sub]}
        people = [who["id"] for who in add]
        self.members[conv] = self.sub in people
        return {"added": people, "already": []}

    def conversation(self, conv):
        if not self.members.get(conv):
            raise chat_link.ChatError(403, "not_a_member")
        return super().conversation(conv)


def test_list_join_and_open_channel(db, monkeypatch):
    api = ChannelApi()
    signed_in(monkeypatch, api)
    with TestClient(Starlette(routes=CHAT_ROUTES)) as client:
        listed = client.get(f"{CHANNELS}/open")
        assert listed.status_code == 200
        assert listed.json() == {"conversations": [{"conv": OPEN, "name": "Engineering", "topic": "Builds"}]}
        assert client.get(f"{CHANNELS}/{OPEN}/messages").status_code == 403

        refused = client.post(f"{CHANNELS}/{PRIVATE}/join")
        assert refused.status_code == 404
        assert refused.json()["error"]["code"] == "not_found"

        joined = client.post(f"{CHANNELS}/{OPEN}/join")
        assert joined.status_code == 200
        assert joined.json()["conv"] == OPEN
        opened = client.get(f"{CHANNELS}/{OPEN}/messages")
        assert opened.status_code == 200
        assert opened.json()["head"] == 1
        assert client.get(f"{CHANNELS}/open").json() == {"conversations": []}
        assert client.post(f"{CHANNELS}/{OPEN}/join").json() == joined.json()


@pytest.mark.parametrize("during", [
    pytest.param("open_channels", id="list",
                 marks=pytest.mark.variant("Discovery must discard the old organization's names and topics")),
    pytest.param("add_member", id="join",
                 marks=pytest.mark.variant("A switch during the join must stop before the channel's details are read")),
    pytest.param("conversation", id="join_details",
                 marks=pytest.mark.variant("A switch during the second join call must prevent cache insertion")),
])
def test_open_channel_request_rejects_account_switch(db, monkeypatch, during):
    api = ChannelApi()
    link = signed_in(monkeypatch, api)
    call = getattr(api, during)

    def switch(*args):
        reply = call(*args)
        monkeypatch.setattr(chat_link, "signed_in_account", lambda: ("org_other", api.sub))
        return reply

    monkeypatch.setattr(api, during, switch)
    with TestClient(Starlette(routes=CHAT_ROUTES)) as client:
        reply = (client.get(f"{CHANNELS}/open") if during == "open_channels"
                 else client.post(f"{CHANNELS}/{OPEN}/join"))
    assert reply.status_code == 503
    assert reply.json()["error"]["code"] == "chat_connecting"
    assert chat_cache.conv_row(db, api.org, OPEN) is None
    assert OPEN not in link.created
    if during == "add_member":
        assert ("conversation", OPEN) not in api.calls
