"""The team @brindle contract as agreed with the server (pawdelta-web holds the same files): the fixtures
under tests/fixtures/team_brindle/. The daemon passes what the server says (``features``,
``brindle_in_channels``, ``git_locations``, ``ai``, ``sources``, ``via``, a member's ``presence``) on to the
app as it came, and sends the presence heartbeat as the server takes it.

The files must equal pawdelta-web's copies. Set PAWDELTA_WEB to a pawdelta-web checkout (and
PAWDELTA_WEB_REF to a branch or commit there, to read its fixtures from git instead of the working tree)
to compare them."""

import asyncio
import json
import os
from pathlib import Path
from types import SimpleNamespace

import pytest

from test_chat_link import ORG, FakeApi, message
from test_plan_ownership_contract import canonical, server_copies
from test_routes_chat import ThreadApi, signed_in

from brindle import chat_cache
from brindle.daemon import routes_chat
from brindle.pro import chat_link

FIXTURES = Path(__file__).parent / "fixtures" / "team_brindle"
SERVER_FIXTURES = "tests/fixtures/team_brindle"     # the same folder in pawdelta-web


def fixture(name: str) -> dict:
    return json.loads((FIXTURES / f"{name}.json").read_text(encoding="utf-8"))


BOOT = fixture("bootstrap_features")
CONV = BOOT["conversations"][0]["conv"]


class ContractApi(ThreadApi):
    """A server that answers with the fixtures."""

    def __init__(self) -> None:
        super().__init__(convs={CONV: [message(CONV, n, f"line {n}") for n in range(1, 8)]})
        self.sub = BOOT["me"]["sub"]
        self.members = lambda conv: {"members": [fixture("person_ai_member"),      # FakeApi's is a dict
                                                 fixture("member_presence")]}

    def bootstrap(self) -> dict:
        return BOOT

    def people(self, q, conv=None) -> dict:
        return {"people": [fixture("person_ai")]}

    def request(self, request) -> dict:
        return {"request": fixture("request_via")}


@pytest.mark.variant("the contract itself: a field the server sends that a DTO or route drops or renames; the "
                     "route tests build their own answers, without these fields")
def test_what_the_server_says_about_brindle_reaches_the_app_as_it_came(db, monkeypatch):
    api = ContractApi()
    signed_in(monkeypatch, api)
    answer = fixture("message_sources")
    api.threads[(CONV, answer["root"])] = [answer]
    chat_cache.apply_events(db, api.org, CONV, api.log[CONV])

    state = routes_chat.chat_state(db, {}, {})
    assert state["features"] == BOOT["features"]
    assert {k: state["settings"][k] for k in ("brindle_in_channels", "git_locations")} == {
        k: BOOT["settings"][k] for k in ("brindle_in_channels", "git_locations")}
    assert {c["conv"]: c["company"] for c in state["conversations"]} == {
        c["conv"]: c.get("company", False) for c in BOOT["conversations"]}

    people = {p["sub"]: p for p in routes_chat.chat_people(db, {}, {})["people"]}
    assert people[fixture("person_ai")["sub"]]["ai"] is True
    member, maya = routes_chat.chat_members(db, {"conv": CONV}, {})["members"]
    assert member["ai"] is True
    assert maya["presence"] == fixture("member_presence")["presence"]

    page = asyncio.run(routes_chat.chat_thread({"conv": CONV, "root": str(answer["root"])}, {}))
    [reply] = page["messages"]
    assert (reply["sources"], reply["kind"], reply["by"]["kind"]) == (
        answer["sources"], answer["kind"], answer["by"]["kind"])

    request = fixture("request_via")
    got = routes_chat.chat_request(db, {"request": request["request"]}, {})
    assert (got["via"], got["about"]) == (request["via"], request["about"])


@pytest.mark.variant("the request as the server recorded it, not only that one is sent")
def test_the_presence_heartbeat_is_sent_as_the_contract_has_it():
    want, sent = fixture("presence_heartbeat"), []

    def call(method, path, form=None, **kw):        # the HTTP client, under the signed-in request
        sent.append((method, path, dict(form)))
        return 200, {}

    client = SimpleNamespace(base="https://pro.example", call=call)
    record = {"refresh_token": "r", "access_token": "t", "access_expires_at": 2e12}
    store = SimpleNamespace(load=lambda: record)
    chat_link.ChatApi(ORG, session=lambda: (client, store), device=lambda: "d1").presence(lambda: True)
    assert sent == [(want["method"], want["path"].replace("{org}", ORG), want["body"])]


@pytest.mark.variant("holds the fixtures to pawdelta-web's copies; covers no brindle code of its own")
def test_the_fixtures_equal_the_servers_copies():
    checkout = os.environ.get("PAWDELTA_WEB")
    if not checkout or not Path(checkout).is_dir():
        pytest.skip("PAWDELTA_WEB names no pawdelta-web checkout to compare the fixtures with")
    theirs = server_copies(Path(checkout), os.environ.get("PAWDELTA_WEB_REF"), SERVER_FIXTURES)
    ours = {p.name: p.read_text() for p in FIXTURES.glob("*.json")}
    assert sorted(ours) == sorted(theirs)
    assert [n for n in sorted(ours) if canonical(ours[n]) != canonical(theirs[n])] == []
