import base64
import json

import pytest

from brindle.media import server_client

from .test_api import api  # noqa: F401

TEAM = "80d7bcd1-49f0-4572-8e8e-2df7bfb84e55"
STATE = "s" * 43
CODE = "a" * 64 + "~" + "/" * 2048
CALL = "/v1/media/connect"
POSTING = f"/orgs/{TEAM}/media/posting"


@pytest.fixture
def network(monkeypatch, request):
    encoded = base64.urlsafe_b64encode(json.dumps({"team": TEAM}).encode()).decode().rstrip("=")
    client = server_client.MediaServerClient(f"header.{encoded}.signature", revision="current")
    monkeypatch.setattr(server_client.MediaServerClient, "connected", lambda: client)
    accounts = []
    bluesky_state = getattr(request, "param", True)

    def request(method, target, headers, body, output, **kwargs):
        status = 200
        if method == "POST" and target == f"{POSTING}/connect/bluesky":
            reply = {"authorize_url": "https://bsky.example/oauth?request_uri=urn%3Apar%3Aexample", "expires_at": 2_000_000_000}
            if bluesky_state:
                reply["state"] = STATE
        elif method == "POST" and target == f"{POSTING}/connect/x":
            reply = {"authorize_url": f"https://x.example/oauth?state={STATE}", "expires_at": 2_000_000_000}
        elif method == "POST" and target == f"{POSTING}/connect/instagram":
            status, reply = 404, {"error": "platform_unavailable"}
        elif method == "POST" and target == f"{POSTING}/connect/finish":
            data = json.load(body)
            if data.get("code") not in (CODE, "valid-code") or data.get("state") != STATE or data.get("timezone") != "UTC":
                status, reply = 400, {"error": "invalid_state"}
            else:
                platform = "bluesky" if data["code"] == CODE else "x"
                accounts.append({"account_id": f"{platform}:12", "handle": "@acme", "platform": platform, "status": "connected"})
                reply = {"account": accounts[-1]}
        elif method == "GET" and target == f"{POSTING}/accounts":
            reply = {"accounts": accounts}
        elif method == "GET" and target.partition("?")[0] == "/api/media/accounts":
            reply = {"accounts": [{"id": "row", "serverId": a["account_id"], "handle": a["handle"]} for a in accounts]}
        else:
            raise AssertionError("Unexpected posting request")
        output.write(json.dumps(reply).encode())
        output.seek(0)
        return status, "application/json"

    monkeypatch.setattr(server_client, "_request", request)
    return client


@pytest.mark.parametrize(("platform", "code"), [
    pytest.param("bluesky", CODE, marks=pytest.mark.variant(
        "Bluesky returns the state beside the URL, and its issuer-prefixed code is the longest accepted.")),
    pytest.param("x", "valid-code", marks=pytest.mark.variant("Existing providers put the state in the browser URL.")),
])
def test_staff_can_finish_connect_and_read_the_server_account(api, network, platform, code):
    grant = api("POST", f"{CALL}/{platform}", params={"_media_source": "server-if-connected"})
    assert grant.status_code == 200
    assert api("GET", f"{CALL}/accounts").json()["accounts"] == []

    payload = {"state": grant.json()["state"], "code": code, "timezone": "UTC", "session": grant.json()["session"]}
    result = api("POST", f"{CALL}/finish", json=payload)
    assert result.status_code == 200
    assert api("GET", f"{CALL}/accounts").json()["accounts"] == [result.json()["account"]]
    # The app's own account list is the server's too, so its rows and the network accounts share an id.
    rows = api("GET", "/v1/media/accounts", params={"_media_source": "server-if-connected"}).json()["accounts"]
    assert [row["serverId"] for row in rows] == [result.json()["account"]["account_id"]]
    # Never the Mac's rows, which have no such id, while a server session is up.
    assert [row["id"] for row in rows] == ["row"]


def test_a_login_meant_for_a_replaced_store_is_not_started(api, network, monkeypatch):
    forwarded = []
    monkeypatch.setattr(network, "posting_request", lambda *args: forwarded.append(args) or (200, {}))
    refused = api("POST", f"{CALL}/x", params={"_media_source": "server-if-connected", "_media_store": "replaced"})
    assert (refused.status_code, refused.json()["error"]["code"]) == (409, "media_store_changing")
    assert forwarded == []


def test_a_login_started_in_a_replaced_server_session_is_not_finished(api, network):
    grant = api("POST", f"{CALL}/x").json()
    network._revision = "replaced"

    payload = {"state": grant["state"], "code": "valid-code", "timezone": "UTC", "session": grant["session"]}
    result = api("POST", f"{CALL}/finish", json=payload)
    assert result.status_code == 403
    assert result.json()["error"]["code"] == "signed_out"
    assert api("GET", f"{CALL}/accounts").json()["accounts"] == []


@pytest.mark.parametrize(("platform", "network"), [
    ("instagram", True),
    pytest.param("bluesky", False, marks=pytest.mark.variant("A PAR grant without response state cannot be matched in the app.")),
], indirect=["network"])
def test_unavailable_platform_does_not_create_an_account(api, network, platform):
    result = api("POST", f"{CALL}/{platform}")

    assert result.status_code == 404
    assert result.json()["error"]["code"] == "platform_unavailable"
    assert api("GET", f"{CALL}/accounts").json()["accounts"] == []
