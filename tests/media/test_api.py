"""The daemon's Media endpoints: the switch round-trip and the app's three screens' data."""

import json
import queue
import time
from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import closing, nullcontext
from datetime import datetime, timezone
from io import BytesIO
from threading import BoundedSemaphore, Event, Semaphore
from types import SimpleNamespace

import pytest
from starlette.testclient import TestClient

from brindle import pidctl
from brindle.daemon import routes_media_support
from brindle.daemon.app import build_app
from brindle.media import entry, onboarding, server_client, settings
from brindle.media.clock import SystemClock
from brindle.media.store import MediaStore
from brindle.media.types import Platform

from .media_fixtures import add_account, add_delivery

TOKEN = "t" * 43
BEARER = {"Authorization": f"Bearer {TOKEN}"}
SESSION = "/v1/media/server/session"
server_request = server_client._request        # what the `stores` fixture replaces


@pytest.fixture
def api():
    client = TestClient(build_app(TOKEN, port=8123))
    return lambda method, path, **kw: client.request(method, path, headers=BEARER, **kw)


def test_media_server_client_uses_team_data_only_while_connected(monkeypatch):
    class Vault:
        record = None

        def load(self):
            return self.record

        def save(self, record):
            self.record = record

        def delete(self):
            self.record = None
            return True

    token = "signed-team-session"
    code, expired_code, verifier = "desktop-code", "second-desktop-code", "v" * 43
    remote = {
        "/api/media/switch": {"enabled": False},
        "/api/media/today": {"posts": [{"id": "team-post"}]},
        "/api/media/review": {"stories": [{"id": "team-story"}]},
    }
    version = {"id": "team-email-version"}
    version_request = {"accountId": "team-email", "parentId": "team-post", "revision": 1, "kind": "post"}
    missing = {"detail": "Not Found"}
    rejected = False
    reject_enable = False

    class Connection:
        def __init__(self, host, port, **options):
            self.host = host

        def request(self, method, path, *, headers, body):
            self.status = None
            if path == "/auth/signin/brindle/exchange":
                self.data = None
                if self.host == "encore.getbrindle.io" and method == "POST" and "Authorization" not in headers:
                    payload = json.load(body)
                    if payload == {"code": code, "code_verifier": verifier}:
                        self.data = {"session_token": token}
                    elif payload == {"code": expired_code, "code_verifier": verifier}:
                        self.data = {"session_token": "expired-session"}
                return
            authorized = self.host == "encore.getbrindle.io" and headers["Authorization"] == f"Bearer {token}"
            if not authorized or rejected:
                self.data = None
            elif method == "POST" and path == "/api/media/email/versions" and json.load(body) == version_request:
                self.data = version
            elif method == "POST" and path == "/api/media/review/story/decision":
                self.status, self.data = 404, missing
            elif method == "PUT" and path == "/api/media/switch":
                enabled = json.load(body)["enabled"]
                if enabled and reject_enable:
                    self.status, self.data = 503, None
                else:
                    remote[path] = self.data = {"enabled": enabled}
            else:
                self.data = remote[path]

        def getresponse(self):
            data = BytesIO(json.dumps(self.data).encode())
            response = SimpleNamespace(
                status=self.status or (200 if self.data is not None else 401),
                getheader=lambda name, default: default,
                read=data.read,
                close=data.close,
            )
            return closing(response)

        def close(self):
            pass

    vault = Vault()
    monkeypatch.setattr(server_client, "_vault", lambda: vault)
    monkeypatch.setattr(server_client.keystore, "backend_name", lambda: "keychain")
    monkeypatch.setattr(server_client.http.client, "HTTPSConnection", Connection)
    client = TestClient(build_app(TOKEN), headers=BEARER)

    def media(resource, method="GET", **kw):
        return client.request(method, f"/v1/media/{resource}", params={"_media_source": "server-if-connected"}, **kw)

    for resource, field in (("today", "posts"), ("review", "stories")):
        assert media(resource).json()[field] == []
    assert client.put("/v1/media/switch", json={"enabled": True}).json()["enabled"] is True

    session = "/v1/media/server/session"
    write_text = server_client.private_file.write_text

    def full(path, text):
        if path == settings.server_session_path():
            raise OSError("disk full")
        write_text(path, text)

    with monkeypatch.context() as failing:
        failing.setattr(server_client.private_file, "write_text", full)
        with pytest.raises(OSError):
            server_client.set_session(token)
    assert remote["/api/media/switch"]["enabled"] is False
    assert client.get(session).json()["connected"] is False
    assert MediaStore().switched_on()

    local_store = client.get(session).json()["store"]
    connected = client.post(session, json={"code": code, "code_verifier": verifier}).json()
    assert (connected["connected"], connected["available"]) == (True, True)
    assert connected["store"] not in (local_store, token)
    assert media("switch").json() == {"enabled": True, "available": True}
    for resource in ("today", "review"):
        assert media(resource).json() == remote[f"/api/media/{resource}"]
    assert media("email/versions", "POST", json=version_request).json() == version
    failed_write = media("review/story/decision", "POST", json={"versions": [], "email": {}})
    assert failed_write.status_code == 404
    assert failed_write.json()["error"]["message"] == missing["detail"]
    assert not MediaStore().switched_on()
    assert client.put("/v1/media/switch", json={"enabled": True}).status_code == 409
    assert media("release-link").json()["connected"] is False

    assert media("switch", "PUT", json={"enabled": False}).status_code == 200
    assert client.post(session, json={"code": code, "code_verifier": verifier}).json()["connected"] is True
    assert media("switch").json()["enabled"] is False

    with monkeypatch.context() as failing:      # signing in again, but the new session can't be recorded
        failing.setattr(server_client.private_file, "write_text", full)
        with pytest.raises(OSError):
            server_client.set_session(token)
    assert media("today").json() == remote["/api/media/today"]      # the one before still works
    invalid_session = client.post(session, json={"code": expired_code, "code_verifier": verifier})
    assert (invalid_session.status_code, invalid_session.json()["error"]["code"]) == (403, "signed_out")
    rejected = True
    refusal = media("review")
    assert refusal.status_code == 403
    assert refusal.json()["error"]["code"] == "signed_out"

    assert client.delete(session).json()["connected"] is False
    assert not MediaStore().switched_on()
    assert media("review").json()["stories"] == []

    rejected = False
    reject_enable = True
    assert client.put("/v1/media/switch", json={"enabled": True}).status_code == 200
    assert client.post(session, json={"code": code, "code_verifier": verifier}).json()["connected"] is True
    assert not MediaStore().switch_allows_media()
    assert media("switch").json()["enabled"] is False
    reject_enable = False
    assert media("switch", "PUT", json={"enabled": True}).json()["enabled"] is True


@pytest.mark.parametrize("work", [
    pytest.param("scheduled", marks=pytest.mark.variant(
        "A scheduled social delivery must block team connection before the desktop sign-in code is redeemed",
    )),
    pytest.param("pending", marks=pytest.mark.variant("Provider processing still needs the local runner")),
    pytest.param("unsettled", marks=pytest.mark.variant("A post whose status couldn't be read is settled by the local runner")),
    pytest.param("hosted", marks=pytest.mark.variant("A post handed to the posting service still needs its local receipt")),
    pytest.param("email", marks=pytest.mark.variant("Queued email is stored outside the social delivery queue")),
    pytest.param("email sending", marks=pytest.mark.variant("An email on its way to its provider may need the local pass to settle it")),
    pytest.param("email accepted", marks=pytest.mark.variant("An email its provider scheduled still needs its local receipt")),
    pytest.param("launch hold", marks=pytest.mark.variant("An approved launch post awaiting its hold still needs the local runner.")),
    pytest.param("busy", marks=pytest.mark.variant("An active local pass must block connection before the code is redeemed")),
])
def test_media_server_client_refuses_to_connect_with_scheduled_local_posts(api, monkeypatch, work):
    def transport(*args, **kwargs):
        pytest.fail("Media must keep the one-time code if the local queue blocks connection")

    monkeypatch.setattr(server_client, "_request", transport)
    monkeypatch.setattr(server_client.keystore, "backend_name", lambda: "keychain")
    assert api("PUT", "/v1/media/switch", json={"enabled": True}).status_code == 200
    with closing(MediaStore()) as store:
        stamp = SystemClock().now().isoformat()
        if work.startswith("email"):
            store.conn.execute(
                "INSERT INTO media_email_accounts (id, provider, created_at) VALUES ('news', 'mailchimp', ?)", (stamp,)
            )
            store.conn.execute(
                """INSERT INTO media_email_drafts (id, account_id, subject, blocks_json, state, content_hash,
                   delivery_state, due_at, created_at, updated_at) VALUES
                   ('waiting', 'news', 'Newsletter', '[]', 'scheduled', 'hash', ?, ?, ?, ?)""",
                ({"email": "queued", "email sending": "sending"}.get(work, "scheduled"), stamp, stamp, stamp),
            )
            if work == "email sending":
                store.conn.execute("UPDATE media_email_drafts SET state = 'approved'")
        elif work == "launch hold":
            from brindle.media import made_launches
            from .media_fixtures import add_account

            clock = SystemClock()
            add_account(store, Platform.X)
            launch = made_launches.create(store, {
                "name": "Winter Blend", "launchAt": stamp, "hold": "page",
                "pageUrl": "https://example.org/winter-blend", "networks": ["x"],
            }, clock)
            day = next(post for post in launch["posts"] if post["phase"] == "day")
            made_launches.approve(store, launch["id"], day["id"], clock)
        elif work != "busy":
            add_delivery(store, Platform.INSTAGRAM, "waiting", stamp, state="scheduled")
            if work == "hosted":
                store.conn.execute("UPDATE media_deliveries SET state = 'hosted' WHERE id = 'waiting'")
            if work in ("pending", "unsettled"):
                store.conn.execute(
                    "UPDATE media_deliveries SET state = ?, pending_json = '{}' WHERE id = 'waiting'",
                    ("pending" if work == "pending" else "reconcile_required",),
                )

        lock = entry._run_lock(store) if work == "busy" else nullcontext()
        with lock:
            response = api("POST", "/v1/media/server/session", json={"code": "desktop-code", "code_verifier": "v" * 43})
    assert response.status_code == 409
    if work != "busy":
        assert response.json()["error"]["message"] == f"1 posts are still scheduled on {pidctl.THIS_MACHINE}. Send or cancel them first."
    assert api("GET", "/v1/media/server/session").json()["connected"] is False
    assert MediaStore().switched_on()


def test_switch_round_trips_through_the_engines_own_setting(api):
    assert api("PUT", "/v1/media/switch", json={"enabled": True}).json() == {"enabled": True}
    assert MediaStore().switched_on()          # the engine's marker, the one `brindle media on` writes
    assert api("PUT", "/v1/media/switch", json={"enabled": "yes"}).status_code == 400
    assert api("PUT", "/v1/media/switch", json={"enabled": False}).json() == {"enabled": False}
    assert not MediaStore().switched_on()
    # Off: the screens read empty and leave the database unopened.
    assert api("GET", "/v1/media/sources").json()["sources"] == []
    assert not MediaStore().exists()


def test_sources_accounts_and_rule_update(api):
    api("PUT", "/v1/media/switch", json={"enabled": True})
    with closing(MediaStore()) as store:
        add_account(store, Platform.BLUESKY)
        store.conn.execute(
            "INSERT INTO media_sources (id, kind, name, visibility, created_at) "
            "VALUES ('s1', 'github', 'team/next', 'private', '2026-12-01T00:00:00+00:00')")

    [source] = api("GET", "/v1/media/sources").json()["sources"]
    assert (source["id"], source["kind"], source["visibility"]) == ("s1", "github", "private")
    assert source["rule"] == "Background only"      # a private source's default

    put = api("PUT", "/v1/media/sources/s1/rule", json={"rule": "Numbers only, no names"})
    assert put.json()["rule"] == "Numbers only, no names"
    [source] = api("GET", "/v1/media/sources").json()["sources"]
    assert source["rule"] == "Numbers only, no names"
    with closing(MediaStore()) as store:
        stored = json.loads(store.conn.execute("SELECT rule_json FROM media_sources").fetchone()[0])
    assert stored["text"] == "Numbers only, no names"
    assert api("PUT", "/v1/media/sources/nope/rule", json={"rule": "Quote freely"}).status_code == 404

    [account] = api("GET", "/v1/media/accounts").json()["accounts"]
    assert (account["platform"], account["group"]) == ("bluesky", "Bluesky")
    assert api("GET", "/v1/media/today").json()["posts"] == []


@pytest.mark.variant("Previously stored fragments must match a new address for the same fetched page.")
def test_add_source_matches_a_stored_address_with_another_fragment(api):
    with closing(MediaStore()) as store:
        store.conn.execute(
            "INSERT INTO media_sources (id, kind, name, config_json, created_at) VALUES (?, ?, ?, ?, ?)",
            ("news", "website", "News", json.dumps({"url": "https://EXAMPLE.com:443/news#a"}),
             "2026-12-01T00:00:00+00:00"),
        )
    saved = api("POST", "/v1/media/sources", json={"address": "https://example.com/news#b"})
    assert saved.status_code == 200
    assert saved.json()["id"] == "news"
    distinct = api("POST", "/v1/media/sources", json={"address": "example.com/News"})
    assert distinct.status_code == 200
    assert distinct.json()["id"] != "news"
    assert distinct.json()["name"] == "example.com/News"
    listed = api("GET", "/v1/media/sources").json()["sources"]
    assert len(listed) == 2 and distinct.json() in listed


def test_add_source_duplicate_from_onboarding_at_limit(api):
    address = "example.com"
    with closing(MediaStore()) as store:
        onboarding.save_setup(store, {
            "accounts": [{"platform": "x", "handle": "acme"}],
            "voice": "Plain", "approve": True,
            "sources": [{"kind": "feed", "name": address}] + [
                {"kind": "site", "name": f"example.org/{i}"} for i in range(49)
            ],
        }, SystemClock())
    existing = api("GET", "/v1/media/sources").json()["sources"]
    for equivalent in ("https://EXAMPLE.com/", "https://example.com:443"):
        saved = api("POST", "/v1/media/sources", json={"address": equivalent})
        assert saved.status_code == 200
        assert saved.json() == next(source for source in existing if source["name"] == address)
    assert api("POST", "/v1/media/sources", json={"address": "example.net"}).status_code == 400
    assert api("GET", "/v1/media/sources").json()["sources"] == existing


@pytest.mark.parametrize("address", [
    pytest.param("http://127.0.0.1/news", id="private-address", marks=pytest.mark.variant(
        "An address on the machine itself must be refused, so Encore never reads private pages.")),
    pytest.param("https://example.com/news/%2e%2e/archive", id="ambiguous-path", marks=pytest.mark.variant(
        "Public website URLs with ambiguous paths must also be refused before saving.")),
])
def test_add_source_invalid_address_or_media_off(api, address):
    api("PUT", "/v1/media/switch", json={"enabled": False})
    assert api("POST", "/v1/media/sources", json={"address": "example.com"}).status_code == 409
    assert not MediaStore().exists()
    api("PUT", "/v1/media/switch", json={"enabled": True})
    refused = api("POST", "/v1/media/sources", json={"address": address})
    assert refused.status_code == 400
    assert refused.json()["error"]["code"] == "invalid"
    assert api("GET", "/v1/media/sources").json()["sources"] == []


@pytest.fixture
def stores(monkeypatch):
    """Selects local Media (None) or a team's session; ``forwarded`` lists what reached a team's server."""
    marker = settings.server_session_path()
    marker.parent.mkdir(parents=True, exist_ok=True)

    def set_session(revision):
        if revision is None:
            marker.unlink(missing_ok=True)
        else:
            server_client.private_file.write_text(marker, revision)

    monkeypatch.setattr(server_client, "_vault", lambda: SimpleNamespace(load=lambda: {
        "revision": marker.read_text(encoding="ascii"), "token": "team-session",
    }))
    forwarded = []

    def request(method, path, headers, body, output, **kwargs):
        forwarded.append(path)
        output.write(b"{}")
        output.seek(0)
        return 200, "application/json"

    monkeypatch.setattr(server_client, "_request", request)
    monkeypatch.setattr(server_client, "_SWITCH_SECONDS", 60)       # these servers answer: a busy machine must not decide
    return SimpleNamespace(set_session=set_session, forwarded=forwarded)


STORE_CHANGES = [
    pytest.param("team-a", "team-b", id="team-to-team", marks=pytest.mark.variant(
        "A write meant for one team must not be forwarded to another connected team.")),
    pytest.param("team-a", None, id="team-to-local", marks=pytest.mark.variant(
        "A disconnected session must not fall through to the local store.")),
    pytest.param(None, "team-a", id="local-to-team", marks=pytest.mark.variant(
        "A request for the local store must not be forwarded to a newly connected team.")),
]


@pytest.mark.parametrize(("before", "after"), STORE_CHANGES)
def test_media_write_refuses_a_store_change_before_it_reaches_the_daemon(api, stores, before, after):
    stores.set_session(before)
    named = {"_media_source": "server-if-connected",
             "_media_store": api("GET", SESSION).json().get("store")}
    stores.forwarded.clear()        # naming the store reads its switch too
    stores.set_session(after)

    for method, resource, body in (("POST", "sources", {"address": "example.com"}), ("PUT", "switch", {"enabled": False})):
        refused = api(method, f"/v1/media/{resource}", params=named, json=body)
        assert (refused.status_code, refused.json().get("error", {}).get("code")) == (409, "media_store_changing")
    assert stores.forwarded == []
    assert not MediaStore().exists()
    # A read shows whichever store is selected now.
    assert api("GET", "/v1/media/sources", params=named).status_code == 200


@pytest.mark.parametrize(("before", "after"), STORE_CHANGES)
def test_media_write_refuses_a_store_change_during_staff_check(api, monkeypatch, stores, before, after):
    stores.set_session(before)
    checking, release = Event(), Event()

    def require_staff():
        checking.set()
        assert release.wait(5)

    monkeypatch.setattr(settings, "require_staff", require_staff)
    with ThreadPoolExecutor(max_workers=1) as pool:
        pending = pool.submit(api, "POST", "/v1/media/sources",
                              params={"_media_source": "server-if-connected"}, json={"address": "example.com"})
        try:
            assert checking.wait(5)
            stores.set_session(after)
        finally:
            release.set()
        refused = pending.result()
    assert (refused.status_code, refused.json().get("error", {}).get("code")) == (409, "media_store_changing")
    assert stores.forwarded == []
    assert not MediaStore().exists()


def test_a_store_read_waits_for_a_session_change_still_running(monkeypatch, stores):
    """The app reads the store after losing a change's reply: the change may not have ended yet."""
    stores.set_session("team-a")
    changing, release, waiting, settled = Event(), Event(), Event(), Event()

    class Change(Future):
        def add_done_callback(self, fn):        # what waiting on the change comes down to
            super().add_done_callback(fn)
            waiting.set()
            settled.set()

    def exchange(code, verifier, enable):
        changing.set()
        assert release.wait(5)
        stores.set_session("team-b")

    monkeypatch.setattr(routes_media_support, "Future", Change)
    monkeypatch.setattr(server_client, "exchange_session", exchange)
    with TestClient(build_app(TOKEN), headers=BEARER) as client, ThreadPoolExecutor(max_workers=2) as callers:
        callers.submit(client.post, SESSION, json={"code": "code", "code_verifier": "verifier"})
        try:
            assert changing.wait(5)
            read = callers.submit(client.get, SESSION)
            read.add_done_callback(lambda _: settled.set())      # a read that didn't wait answers instead
            assert settled.wait(5)
            assert waiting.is_set()
        finally:
            release.set()
        assert read.result().json()["store"] == "team-b"


def _reply(output, data, status=200):
    output.write(json.dumps(data).encode())
    output.seek(0)
    return status, "application/json"


@pytest.mark.parametrize(("after", "enabled"), [
    pytest.param("team-b", False, id="team-to-team", marks=pytest.mark.variant(
        "A race: the first team's switch must not be answered under the next team's name.")),
    pytest.param(None, True, id="team-to-local", marks=pytest.mark.variant(
        "The local store's switch is read another way, and must replace the team's too.")),
])
def test_switch_and_store_are_one_stores_when_the_team_changes_during_the_read(api, monkeypatch, stores, after, enabled):
    stores.set_session("team-a")

    def request(method, path, headers, body, output, **kwargs):
        if server_client.store_identity() != "team-a":
            return _reply(output, {"enabled": enabled})
        stores.set_session(after)
        return _reply(output, {"enabled": not enabled})

    monkeypatch.setattr(server_client, "_request", request)
    answer = api("GET", SESSION).json()
    assert (answer["store"], answer["enabled"]) == (after or "local", enabled)


@pytest.mark.parametrize("call", [
    pytest.param(lambda client: client.switch(), id="read"),
    pytest.param(lambda client: client.turn_on(time.monotonic() + 60), id="write", marks=pytest.mark.variant(
        "A sign-in's own write is answered while the session is locked, so its reply is capped too.")),
])
def test_switch_and_store_read_stops_at_a_reply_too_long_for_a_switch(monkeypatch, call):
    body = BytesIO(b'{"enabled": true}' + b" " * 2**22)

    class Connection:
        def __init__(self, *args, **options):
            pass

        def request(self, *args, **options):
            pass

        def getresponse(self):
            return closing(SimpleNamespace(status=200, getheader=lambda name, default: default,
                                           read=body.read, close=lambda: None))

        def close(self):
            pass

    monkeypatch.setattr(server_client.http.client, "HTTPSConnection", Connection)
    with pytest.raises(server_client.ServiceError):
        call(server_client.MediaServerClient("token"))
    assert body.tell() < 2**22      # Windows reads 1 MiB at a time


@pytest.mark.parametrize("why", [
    pytest.param("refused", marks=pytest.mark.variant("The server's refusal, which may quote the token, must not reach the answer.")),
    pytest.param("moving", marks=pytest.mark.variant("A store that moves on every read must end the read with the newest one.")),
    pytest.param("keychain", marks=pytest.mark.variant("A session the keychain won't give still has a name.")),
])
def test_switch_and_store_name_the_store_when_its_switch_cannot_be_read(api, monkeypatch, stores, why):
    stores.set_session("team-0")
    reads = []

    def request(method, path, headers, body, output, **kwargs):
        reads.append(path)
        if why == "refused":
            return _reply(output, {"detail": "team-session has expired"}, 401)
        if why == "moving":
            stores.set_session(f"team-{len(reads)}")
        return _reply(output, {"enabled": True})

    monkeypatch.setattr(server_client, "_request", request)
    if why == "keychain":
        monkeypatch.setattr(server_client, "_vault", lambda: SimpleNamespace(load=lambda: None))
    response = api("GET", SESSION)
    assert response.status_code == 200
    answer = response.json()
    assert answer.pop("available") in (True, False)
    assert answer == {"connected": True, "store": server_client.store_identity(), "enabled": None}


def test_switch_and_store_answers_dont_pile_up_reads_of_a_server_that_stalls(api, monkeypatch, stores):
    stores.set_session("team-a")
    release, reads, reached, slots = Event(), [], Semaphore(0), BoundedSemaphore(2)

    def request(method, path, headers, body, output, **kwargs):
        reads.append(path)
        reached.release()
        assert release.wait(30)
        return _reply(output, {"enabled": True})

    class Overdue(queue.Queue):
        """Time runs out as soon as the read is at the server, however long its thread took to get there."""

        def get(self, block=True, limit=None):
            assert limit is not None and limit <= server_client._SWITCH_SECONDS     # or the answer waits for ever
            assert reached.acquire(True, 30)
            raise queue.Empty

    def answer():
        got = api("GET", SESSION).json()
        return got["store"], got["enabled"]

    monkeypatch.setattr(server_client, "_request", request)
    monkeypatch.setattr(server_client, "_switch_reads", slots)
    with monkeypatch.context() as spent:
        spent.setattr(server_client, "_SWITCH_SECONDS", 0)
        assert (answer(), reads) == (("team-a", None), [])      # no time left: none is started
    with monkeypatch.context() as stalled:
        stalled.setattr(server_client, "queue", SimpleNamespace(SimpleQueue=Overdue, Empty=queue.Empty))
        try:
            assert [answer() for _ in range(4)] == [("team-a", None)] * 4
            assert len(reads) == 2
        finally:
            release.set()
    for _ in range(2):      # both reads have ended, and given their slots back
        assert slots.acquire(True, 30)
    slots.release(2)
    assert answer() == ("team-a", True)


@pytest.fixture
def signing_in(monkeypatch, stores):
    """A sign-in from ``before`` whose code is good: what follows is up to the server's switch."""
    def start(before):
        stores.set_session(before)
        vault = server_client._vault()
        vault.save = lambda record: None
        monkeypatch.setattr(server_client, "_vault", lambda: vault)
        monkeypatch.setattr(server_client.keystore, "backend_name", lambda: "keychain")
        monkeypatch.setattr(server_client, "_redeem_code", lambda *args: "next-session")

    return start


@pytest.mark.parametrize(("before", "enable", "unreadable", "enabled"), [
    pytest.param("team-a", True, None, True, id="next-team-turned-on", marks=pytest.mark.variant(
        "Carrying the switch over only on a first connection would leave the next team off.")),
    pytest.param(None, False, None, False, id="left-as-it-is", marks=pytest.mark.variant(
        "Off on this Mac's own switch, or on another team's, must not be overridden by the first connection's carry-over.")),
    pytest.param("team-a", True, "after", None, id="unreadable-after", marks=pytest.mark.variant(
        "A switch that can't be read back must not make a saved sign-in look failed.")),
    pytest.param("team-a", True, "throughout", None, id="unreadable-throughout", marks=pytest.mark.variant(
        "The code is spent by the first read, so a switch it can't read must not lose the session.")),
])
def test_switch_and_store_after_a_sign_in_that_says_whether_to_turn_on(
    api, monkeypatch, signing_in, before, enable, unreadable, enabled,
):
    signing_in(before)
    team = {"enabled": False}

    def request(method, path, headers, body, output, **kwargs):
        if method == "PUT":
            team.update(json.load(body))
        elif unreadable == "throughout" or (unreadable and server_client.store_identity() != before):
            # A failure, whatever code it carries: only the status can refuse the session.
            return _reply(output, {"error": {"code": "signed_out", "message": "the server's own words"}}, 500)
        return _reply(output, team)

    monkeypatch.setattr(server_client, "_request", request)
    response = api("POST", SESSION, json={"code": "code", "code_verifier": "v" * 43, "enable": enable})
    assert response.status_code == 200
    answer = response.json()
    assert answer["connected"] and answer["store"] == answer["saved"] == server_client.store_identity() != before
    assert answer["enabled"] is enabled
    assert team["enabled"] is enable


@pytest.mark.parametrize(("stalled", "status"), [
    pytest.param("POST", 503, marks=pytest.mark.variant("The code's exchange holds the local runner while it waits.")),
    pytest.param("GET", 200, marks=pytest.mark.variant("The code is spent by the first read, so the session is kept without it.")),
    ("PUT", 200),
])
def test_switch_and_store_sign_in_ends_when_the_server_stalls(api, monkeypatch, signing_in, stalled, status):
    redeem = server_client._redeem_code
    signing_in("team-a")
    monkeypatch.setattr(server_client, "_redeem_code", redeem)
    release, ended, waits, sent = Event(), Event(), [], []
    late = SimpleNamespace(monotonic=lambda: float("inf"))

    class Wait(queue.Queue):
        """Time runs out as soon as the stalled request is at the server, however long its thread took to get there."""

        def __init__(self):
            super().__init__()
            waits.append(self)

        def get(self, block=True, limit=None):
            # (now + 15) - now rounds a hair past 15 while the clock stands still, as it can on Windows.
            assert limit is not None and limit <= server_client._SIGN_IN_SECONDS + 0.001
            answer = super().get(True, 30)
            if answer is None:
                raise queue.Empty
            return answer

    def request(method, path, headers, body, output, **kwargs):
        if method == stalled:
            if waits:
                waits[-1].put(None)
            assert release.wait(5)
            try:
                sent.append(body and body.read())
            finally:
                ended.set()
        return _reply(output, {"session_token": "next-session"} if method == "POST" else {"enabled": False})

    monkeypatch.setattr(server_client, "queue", SimpleNamespace(SimpleQueue=Wait, Empty=queue.Empty))
    monkeypatch.setattr(server_client, "_request", request)
    try:
        response = api("POST", SESSION, json={"code": "code", "code_verifier": "v" * 43, "enable": True})
        store = server_client.store_identity()
        with monkeypatch.context() as later:
            later.setattr(server_client, "time", late)
            release.set()
            assert ended.wait(5)
    finally:
        release.set()
    assert response.status_code == status
    assert (store != "team-a") is (status == 200)
    if stalled != "GET":
        # Once nobody waits for it, a code would be spent for nothing, and turning on could undo an Off pressed since.
        assert sent == []


@pytest.mark.parametrize(("status", "stalls"), [
    pytest.param(403, False, marks=pytest.mark.variant(
        "Its code is the server's own, so going by the code instead of the status would save a refused session.")),
    pytest.param(401, True, marks=pytest.mark.variant(
        "A refusal whose words never arrive must not pass for a switch that can't be read, which saves the session.")),
])
def test_switch_and_store_stay_when_the_server_refuses_the_new_session(api, monkeypatch, signing_in, status, stalls):
    signing_in("team-a")
    body = BytesIO(json.dumps({"error": {"code": "private_code", "message": "the server's own words"}}).encode())

    def read(*args):
        if stalls:
            raise TimeoutError
        return body.read(*args)

    response = SimpleNamespace(status=status, getheader=lambda name, default: default, read=read, close=lambda: None)
    monkeypatch.setattr(server_client, "_request", server_request)
    monkeypatch.setattr(server_client.http.client, "HTTPSConnection", lambda *args, **options: SimpleNamespace(
        request=lambda *args, **options: None, getresponse=lambda: closing(response), close=lambda: None))
    refused = api("POST", SESSION, json={"code": "code", "code_verifier": "v" * 43, "enable": True})
    assert refused.status_code == 403
    assert "own words" not in refused.text and "private_code" not in refused.text
    assert server_client.store_identity() == "team-a"


@pytest.mark.variant("A connected team's new source must be saved on its server, not in the local store.")
def test_add_source_forwarded_when_hosted(api, monkeypatch):
    address = "example.com/news"
    source = {"id": "team-source", "name": address, "kind": "site", "detail": "0 items read",
              "visibility": "public", "rule": "Quote freely"}

    class Server:
        revision = "connected"

        def request(self, method, path, query, body, content_type, output, **kwargs):
            if (method, path, query, json.load(body)) == ("POST", "/media/sources", "", {"address": address}):
                output.write(json.dumps(source).encode())
                output.seek(0)
                return 200, "application/json"
            pytest.fail(f"Unexpected media request: {method} {path}")

    marker = settings.server_session_path()
    marker.parent.mkdir(parents=True, exist_ok=True)
    server_client.private_file.write_text(marker, Server.revision)
    monkeypatch.setattr(server_client.MediaServerClient, "connected", Server)
    saved = api("POST", "/v1/media/sources", json={"address": address},
                params={"_media_source": "server-if-connected", "_media_store": Server.revision})
    assert saved.json() == source
    assert not MediaStore().exists()


@pytest.fixture
def eastern(monkeypatch):
    monkeypatch.setenv("TZ", "EST+5")
    time.tzset()
    yield
    monkeypatch.undo()
    time.tzset()


def hold_clock(monkeypatch, local):
    """Stop the engine's clock at ``local`` (a wall time here), so nothing depends on when the test runs."""
    now = local.astimezone(timezone.utc)
    monkeypatch.setattr(SystemClock, "now", lambda self: now)
    return now


@pytest.mark.skipif(not hasattr(time, "tzset"), reason="the local time zone cannot be set here")
def test_times_shown_without_a_zone_are_the_local_ones(api, eastern, monkeypatch):
    from brindle.media import onboarding, outreach

    api("PUT", "/v1/media/switch", json={"enabled": True})
    now = hold_clock(monkeypatch, datetime(2026, 12, 16, 12))      # a Wednesday
    # late this evening here, which is already tomorrow in UTC
    stamp = datetime(2026, 12, 16, 23, 30).astimezone(timezone.utc).isoformat()
    with closing(MediaStore()) as store:
        add_delivery(store, Platform.X, "Coldframe 2.14 is out", stamp, state="sent")
        # it left five minutes after it was due: what went out is shown at the time it went
        left = datetime.fromisoformat(stamp).replace(minute=35).isoformat()
        store.conn.execute("UPDATE media_deliveries SET sent_at = ?", (left,))
    today = api("GET", "/v1/media/today").json()
    [post] = today["posts"]
    assert post["title"] == "Coldframe 2.14 is out" and post["slots"][0]["time"] == "23:35"
    assert post["sent"] is True and "scheduled" not in post
    assert today["sentToday"] == 1 and today["events"][0]["done"] is True
    assert today["events"][0]["time"] == "23:35"
    assert today["events"][0]["postId"] == post["id"]
    receipts = api("GET", "/v1/media/results").json()["receipts"]
    [send] = receipts["sends"]
    assert (send["day"], send["time"]) == ("Wed", "23:35")
    assert receipts["today"] == send["day"]
    assert onboarding._when(stamp, now) == outreach._when(stamp, now) == "23:30"


def test_sent_today_counts_by_sent_at_and_a_stale_rule_write_is_refused(api, monkeypatch):
    api("PUT", "/v1/media/switch", json={"enabled": True})
    now = hold_clock(monkeypatch, datetime(2026, 12, 16, 12))
    # each wall time takes its own date's offset from UTC
    due, sent_at = (at.astimezone(timezone.utc).isoformat()
                    for at in (datetime(2026, 12, 15, 23, 55), datetime(2026, 12, 16, 0, 5)))
    with closing(MediaStore()) as store:
        # due five minutes before local midnight, sent five after: counted; due today, not yet sent: not
        add_delivery(store, Platform.X, "late", due, state="sent")
        store.conn.execute("UPDATE media_deliveries SET sent_at = ? WHERE id = 'late'", (sent_at,))
        add_delivery(store, Platform.BLUESKY, "pending", now.isoformat(), state="scheduled")
        add_delivery(store, Platform.X, "simulation", now.isoformat(), dry_run=True)
        store.conn.execute(
            "INSERT INTO media_sources (id, kind, name, visibility, created_at) "
            "VALUES ('s1', 'github', 'r', 'public', '2026-12-01T00:00:00+00:00')")
    today = api("GET", "/v1/media/today").json()
    assert today["sentToday"] == 1
    # what is counted as sent today is also listed, and drawn, at the time it went
    [sent] = [post for post in today["posts"] if post.get("sent")]
    assert sent["slots"][0]["time"] == "00:05"
    assert [event["time"] for event in today["events"] if event.get("done")] == ["00:05"]
    assert next(post for post in today["posts"] if post["id"] == "simulation")["previewed"]
    assert next(event for event in today["events"] if event["id"] == "simulation")["previewed"]
    # no address is known, so none is made up; once one is, every screen's read carries it
    assert "url" not in sent
    link = "https://x.com/fern/status/1"
    with closing(MediaStore()) as store:
        store.conn.execute("UPDATE media_deliveries SET permalink = ?, dry_run = 0 WHERE id = 'late'", (link,))
    today = api("GET", "/v1/media/today").json()
    assert [post.get("url") for post in today["posts"] if post.get("sent")] == [link]
    assert [event.get("url") for event in today["events"] if event.get("done")] == [link]
    calendar = api("GET", "/v1/media/calendar").json()["posts"]
    assert [slot["url"] for post in calendar for slot in post["slots"] if "url" in slot] == [link]
    assert next(post for post in calendar if post["id"] == "simulation")["slots"][0]["state"] == "previewed"

    # another window already changed the rule: a write based on the old one is refused, and the new one stands
    assert api("PUT", "/v1/media/sources/s1/rule", json={"rule": "Background only", "was": "Quote freely"}).status_code == 200
    stale = api("PUT", "/v1/media/sources/s1/rule", json={"rule": "Ask me each time", "was": "Quote freely"})
    assert stale.status_code == 409
    assert api("GET", "/v1/media/sources").json()["sources"][0]["rule"] == "Background only"


@pytest.mark.skipif(not hasattr(time, "tzset"), reason="the local time zone cannot be set here")
@pytest.mark.variant("One post can be live on one network, blocked on another and a practice send on a third: each says its own.")
def test_calendar_says_what_became_of_each_send(eastern):
    from brindle.media.calendar import _composition

    slot = {"sent_at": None, "due_at": "2026-12-14T11:00:00+00:00", "requested_at": None, "permalink": None,
            "dry_run": 0, "handle": "@fern", "draft_id": "d", "draft_state": "scheduled", "account_id": "a"}
    row = {"id": "p", "revision": 1, "text": "Hello.", "day": "2026-12-14", "details_json": "{}", "link": None,
           "launch_id": None, "opening": None}
    post = _composition(row, [
        {**slot, "platform": "x", "state": "sent", "sent_at": "2026-12-14T09:00:00+00:00"},
        {**slot, "platform": "bluesky", "state": "blocked"},
        {**slot, "platform": "linkedin", "state": "sent", "dry_run": 1, "sent_at": "2026-12-14T09:00:00+00:00"},
    ])
    assert post["status"] == "sent"
    assert [(s["state"], s.get("flagged", False)) for s in post["slots"]] == [
        ("sent", False), ("failed", True), ("previewed", False),
    ]
    # the send shows when it left, not when it was due
    assert (post["slots"][0]["date"], post["slots"][0]["time"]) == ("2026-12-14", "04:00")


@pytest.mark.variant("A competing source rule update must be locked out between the revision check and write")
def test_rule_write_checks_and_writes_in_one_transaction(api, monkeypatch):
    # A second window's write lands between this one's read and its update: the read must already hold the lock.
    api("PUT", "/v1/media/switch", json={"enabled": True})
    with closing(MediaStore()) as store:
        store.conn.execute(
            "INSERT INTO media_sources (id, kind, name, visibility, created_at) "
            "VALUES ('s1', 'github', 'r', 'public', '2026-12-01T00:00:00+00:00')")
    from brindle.daemon import routes_media

    real = routes_media.rules.parse_rule

    def parse_then_rival_writes(text, **kw):
        import sqlite3

        rival = sqlite3.connect(str(MediaStore().path), 0.05, isolation_level=None)   # the second argument is the wait for a lock, in seconds
        with closing(rival), pytest.raises(sqlite3.OperationalError, match="locked"):
            rival.execute("UPDATE media_sources SET rule_json = '{}' WHERE id = 's1'")
        return real(text, **kw)

    monkeypatch.setattr(routes_media.rules, "parse_rule", parse_then_rival_writes)
    done = api("PUT", "/v1/media/sources/s1/rule", json={"rule": "Background only", "was": "Quote freely"})
    assert done.status_code == 200 and done.json()["rule"] == "Background only"


def test_rule_write_refuses_a_was_that_is_not_text(api):
    api("PUT", "/v1/media/switch", json={"enabled": True})
    with closing(MediaStore()) as store:
        store.conn.execute(
            "INSERT INTO media_sources (id, kind, name, visibility, created_at) "
            "VALUES ('s1', 'github', 'r', 'public', '2026-12-01T00:00:00+00:00')")
    assert api("PUT", "/v1/media/sources/s1/rule", json={"rule": "Quote freely", "was": 5}).status_code == 400


# ---- Set up, Pause and Team: what the screens save in the store -----------


SETUP = {
    "accounts": [{"platform": "bluesky", "handle": "@coldframehq.bsky.social"}],
    "sources": [{"kind": "github", "name": "coldframe/coldframe"}, {"kind": "feed", "name": "coldframe.dev/changelog.xml"}],
    "samples": ["We shipped 2.14. Faster builds, fewer surprises."],
    "neverSay": ["game-changer"],
    "voice": "Plain",
    "approve": True,
}


def test_setup_starts_the_first_pass_and_shows_the_newest_story_first(api, monkeypatch):
    from brindle.daemon import routes_media
    from brindle.media import entry
    from brindle.media.drafts import WriterOutput
    from brindle.media.types import Stakes

    feed = b"""<rss><channel>
        <item><guid>old</guid><title>Old</title><description>Old story.</description>
        <pubDate>Mon, 14 Dec 2026 08:00:00 GMT</pubDate></item>
        <item><guid>new</guid><title>New</title><description>New story.</description>
        <pubDate>Tue, 15 Dec 2026 08:00:00 GMT</pubDate></item>
        </channel></rss>"""
    drafting = []

    def write(self, request):
        with closing(MediaStore()) as store:
            assert store.read_setting("setup_done") == "1"
        today = routes_media.get_today(None, {}, {})
        drafting.append((request.quotable[0].title, today["drafting"], len(today["posts"])))
        return WriterOutput(request.quotable[0].text, Stakes.LOW)

    monkeypatch.setattr(entry, "get_source", lambda url, **kw: (200, feed))
    monkeypatch.setattr(entry.ModelDraftWriter, "write", write)
    monkeypatch.setattr(entry.insights_report, "send", lambda *a, **kw: None)
    hold_clock(monkeypatch, datetime(2026, 12, 16, 12))
    api("PUT", "/v1/media/switch", json={"enabled": True})
    setup = {**SETUP, "sources": SETUP["sources"][1:]}
    assert api("PUT", "/v1/media/setup", json=setup).status_code == 200
    assert drafting == [("New", True, 0), ("Old", True, 1)]
    today = api("GET", "/v1/media/today").json()
    assert len(today["posts"]) == 2 and not today["drafting"]

    original_accounts = api("GET", "/v1/media/setup").json()["accounts"]
    updated = api("PUT", "/v1/media/setup", json={**setup, "accounts": [], "voice": "Warm"})
    assert updated.status_code == 200
    assert updated.json()["voice"] == "Warm"
    assert updated.json()["accounts"] == original_accounts
    assert drafting == [("New", True, 0), ("Old", True, 1)]


@pytest.mark.parametrize("remaining", [
    pytest.param(True, marks=pytest.mark.variant(
        "A model failure must hide its private diagnostic and still let a manual drafting pass produce a draft",
    )),
    pytest.param(False, marks=pytest.mark.variant("the source can be paused before another pass")),
])
def test_failed_drafting_pass_appears_in_today_and_can_run_again(api, monkeypatch, remaining):
    from brindle.media import entry

    feed = b"<rss><channel><item><guid>release</guid><title>Release</title><description>CSV is available.</description></item></channel></rss>"

    def unavailable(*args, **kwargs):
        raise RuntimeError("private model diagnostic")

    monkeypatch.setattr(entry, "get_source", lambda url, **kw: (200, feed))
    monkeypatch.setattr(entry.model_access, "ask", unavailable)
    monkeypatch.setattr(entry.insights_report, "send", lambda *a, **kw: None)
    api("PUT", "/v1/media/switch", json={"enabled": True})
    setup = {**SETUP, "sources": SETUP["sources"][1:]}
    assert api("PUT", "/v1/media/setup", json=setup).status_code == 200
    today = api("GET", "/v1/media/today").json()
    assert [issue["kind"] for issue in today.get("issues", [])] == ["drafting"]
    assert "private model diagnostic" not in json.dumps(today)

    if remaining:
        monkeypatch.setattr(entry.model_access, "ask", lambda *a, **kw: "CSV is available.")
    else:
        with closing(MediaStore()) as store:
            store.conn.execute("UPDATE media_sources SET paused = 1")
            with monkeypatch.context() as offline:
                offline.setattr(entry.airgap, "enabled", lambda: True)
                entry.tick(store, SystemClock())
                assert api("GET", "/v1/media/today").json()["issues"] == today["issues"]
    assert api("POST", "/v1/media/today/draft").status_code == 200
    today = api("GET", "/v1/media/today").json()
    assert today["issues"] == []
    assert len(today["posts"]) == int(remaining)


@pytest.mark.parametrize("processing", [
    pytest.param(False, marks=pytest.mark.variant(
        "A Bluesky 401 before provider acceptance must block the send and pause later deliveries without marking it uncertain",
    )),
    True,
])
def test_expired_account_appears_in_today(api, monkeypatch, processing):
    from brindle import bus
    from brindle.daemon import lifecycle
    from brindle.db import DB
    from brindle.media import entry, queue
    from brindle.media.adapters import HttpResponse
    from brindle.media.adapters.bluesky import BlueskyAdapter
    from brindle.media.adapters.tiktok import TikTokAdapter
    from .test_adapters import FakeHttp

    hold_clock(monkeypatch, datetime(2026, 12, 16, 12))
    monkeypatch.setattr(entry.insights_report, "send", lambda *a, **kw: None)
    api("PUT", "/v1/media/switch", json={"enabled": True})
    platform = Platform.TIKTOK if processing else Platform.BLUESKY
    pending = json.dumps({"publish_id": "accepted", "checks": 1})
    with closing(MediaStore()) as store:
        manual = add_account(store, Platform.X)
        gone = add_account(store, Platform.INSTAGRAM)
        stamp = SystemClock().now().isoformat()
        expired, _ = add_delivery(store, platform, "expired-send", stamp, state="scheduled")
        store.write_setting("dry_run", "0")
        with store.transaction() as conn:
            conn.execute("UPDATE media_accounts SET paused = 1 WHERE id = ?", (manual.id,))
            conn.execute("INSERT INTO media_pauses (account_id, kind, reason, paused_at) VALUES (?, 'manual', 'Holiday', ?)",
                         (manual.id, stamp))
            conn.execute("UPDATE media_accounts SET paused = 1, disconnected = 1 WHERE id = ?", (gone.id,))
            if processing:
                conn.execute("UPDATE media_deliveries SET state = 'pending', pending_json = ? WHERE id = 'expired-send'", (pending,))

    transport = FakeHttp(HttpResponse(401))
    adapter = TikTokAdapter(transport, dry_run=False) if processing else BlueskyAdapter(transport, did="did:plc:team", dry_run=False)
    monkeypatch.setattr(entry, "build_adapters", lambda *a, **kw: {expired: adapter})
    lifecycle._media_sweep()
    issues = api("GET", "/v1/media/today").json().get("issues", [])
    assert {issue["accountId"]: issue["disconnected"] for issue in issues if issue["kind"] == "account"} == {
        expired: False, gone.id: True,
    }
    db = DB()
    with closing(db.conn):
        assert bus.tail(db, kinds=("media.drafts_changed",))
    with closing(MediaStore()) as store:
        receipt = store.conn.execute("SELECT state, pending_json FROM media_deliveries WHERE id = 'expired-send'").fetchone()
        assert tuple(receipt) == (("reconcile_required", pending) if processing else ("blocked", None))
        add_delivery(store, platform, "later-send", stamp, state="scheduled", account_id=expired)
        assert queue.send_due(store, SystemClock(), {expired: adapter}) == []


def test_held_send_stays_visible_from_the_attempt_time(api, monkeypatch):
    from brindle import bus
    from brindle.daemon import lifecycle
    from brindle.db import DB
    from brindle.media import entry
    from brindle.media.adapters import HttpResponse
    from brindle.media.adapters.x import XAdapter

    class Reject:
        def request(self, *args, **kwargs):
            hold_clock(monkeypatch, datetime(2026, 12, 16, 12, 1))
            return HttpResponse(403)

    hold_clock(monkeypatch, datetime(2026, 12, 16, 12))
    api("PUT", "/v1/media/switch", json={"enabled": True})
    with closing(MediaStore()) as store:
        account, _ = add_delivery(store, Platform.X, "rejected", "2026-12-15T12:00:00+00:00", state="scheduled")
        store.write_setting("dry_run", "0")
    adapter = XAdapter(Reject(), dry_run=False)
    # The injected adapter drives real dispatch. Keep unrelated topic discovery offline.
    monkeypatch.setattr(entry.airgap, "enabled", lambda: True)
    monkeypatch.setattr(entry, "build_adapters", lambda *a, **kw: {account: adapter})
    lifecycle._media_sweep()
    db = DB()
    with closing(db.conn):
        assert bus.tail(db, kinds=("media.drafts_changed",))
    for day in (16, 17):
        hold_clock(monkeypatch, datetime(2026, 12, day, 12, 1))
        [issue] = api("GET", "/v1/media/today").json()["issues"]
        assert issue["deliveryId"] == "rejected" and not issue["uncertain"]
    [send] = api("GET", "/v1/media/results", params={"delivery": issue["deliveryId"]}).json()["receipts"]["sends"]
    assert send["id"] == "rejected" and send["state"] == "failed"
    hold_clock(monkeypatch, datetime(2026, 12, 24, 12))
    assert api("GET", "/v1/media/today").json()["issues"] == []
    hold_clock(monkeypatch, datetime(2026, 12, 17, 12, 1))
    with closing(MediaStore()) as store:
        store.conn.execute(
            """INSERT INTO media_deliveries (id, draft_id, revision, account_id, kind, due_at, state, sent_at, created_at, dry_run)
               SELECT 'published', draft_id, revision + 1, account_id, kind, due_at, 'sent', ?, created_at, dry_run
               FROM media_deliveries WHERE id = 'rejected'""",
            (SystemClock().now().isoformat(),),
        )
    assert api("GET", "/v1/media/today").json()["issues"] == []


def test_interrupted_send_can_be_opened_from_today_after_its_original_week(api, monkeypatch):
    from brindle.daemon import lifecycle
    from brindle.media import entry

    hold_clock(monkeypatch, datetime(2026, 12, 16, 12))
    monkeypatch.setattr(entry.airgap, "enabled", lambda: True)
    api("PUT", "/v1/media/switch", json={"enabled": True})
    with closing(MediaStore()) as store:
        add_delivery(store, Platform.X, "interrupted", "2026-12-01T12:00:00+00:00", state="sending")
        store.conn.execute("UPDATE media_drafts SET state = 'scheduled' WHERE id = 'interrupted'")
        with entry._run_lock(store):
            lifecycle._media_sweep()
            assert store.conn.execute("SELECT state FROM media_deliveries").fetchone()[0] == "sending"

    lifecycle._media_sweep()
    [issue] = api("GET", "/v1/media/today").json().get("issues", [])
    assert issue["kind"] == "delivery" and issue["deliveryId"] == "interrupted"
    receipts = api("GET", "/v1/media/results", params={"delivery": issue["deliveryId"]}).json()["receipts"]
    [send] = receipts["sends"]
    assert send["id"] == "interrupted" and send["state"] == "unclear"
    fixed = api("PUT", "/v1/media/results/receipts/interrupted/reconciliation",
                json={"answer": "page", "link": "https://example.com/post"})
    assert fixed.json()["state"] == "sent"
    assert api("GET", "/v1/media/today").json()["issues"] == []


def test_setup_saves_the_whole_result_and_marks_done_last(api, monkeypatch):
    from brindle.media import entry

    monkeypatch.setattr(entry.airgap, "enabled", lambda: True)
    api("PUT", "/v1/media/switch", json={"enabled": True})
    assert api("GET", "/v1/media/setup").json()["done"] is False
    # a setup the engine refuses is not done, and leaves nothing behind
    assert api("PUT", "/v1/media/setup", json={**SETUP, "voice": "Loud"}).status_code == 400
    assert api("PUT", "/v1/media/setup", json={**SETUP, "accounts": []}).status_code == 400
    bad_source = {"kind": "site", "name": "localhost"}
    assert api("PUT", "/v1/media/setup", json={**SETUP, "sources": [*SETUP["sources"], bad_source]}).status_code == 400
    assert api("GET", "/v1/media/setup").json()["done"] is False
    assert api("GET", "/v1/media/accounts").json()["accounts"] == []
    assert api("GET", "/v1/media/sources").json()["sources"] == []

    saved = api("PUT", "/v1/media/setup", json=SETUP).json()
    first_id = saved["accounts"][0]["id"]
    assert saved["done"] is True and saved["voice"] == "Plain" and saved["neverSay"] == ["game-changer"]

    # "reopen Media": a later read, from the store alone, shows all of it
    again = api("GET", "/v1/media/setup").json()
    assert again == saved
    assert [s["name"] for s in again["sources"]] == ["coldframe/coldframe", "coldframe.dev/changelog.xml"]
    assert again["samples"] == SETUP["samples"] and again["approve"] is True
    assert [a["handle"] for a in api("GET", "/v1/media/accounts").json()["accounts"]] == ["@coldframehq.bsky.social"]

    # the same account on a second setup keeps its id; nothing is doubled
    second = api("PUT", "/v1/media/setup", json={**SETUP, "approve": False, "neverSay": []}).json()
    assert [a["id"] for a in second["accounts"]] == [first_id] and len(second["sources"]) == 2
    assert second["approve"] is False and second["neverSay"] == []

    # handles and names that slug to the same text are different accounts and sources: none overwrites another
    both = {"accounts": [{"platform": "bluesky", "handle": "@brand.name"}, {"platform": "bluesky", "handle": "@brand-name"}],
            "sources": [{"kind": "github", "name": "a/b-c"}, {"kind": "github", "name": "a-b/c"},
                        {"kind": "feed", "name": "https://example.com/News"}, {"kind": "feed", "name": "https://EXAMPLE.com/news"},
                        {"kind": "feed", "name": "https://example.com/news"}]}
    api("PUT", "/v1/media/setup", json={**SETUP, **both})
    third = api("PUT", "/v1/media/setup", json={**SETUP, **both}).json()
    assert sorted(a["handle"] for a in third["accounts"]) == ["@brand-name", "@brand.name", "@coldframehq.bsky.social"]
    assert len({a["id"] for a in third["accounts"]}) == 3
    # two feed addresses differing in the path's case are two feeds; one differing only in the host's case is the same
    assert len(third["sources"]) == 6 and len({s["id"] for s in third["sources"]}) == 6
    assert [a["id"] for a in third["accounts"] if a["handle"] == "@coldframehq.bsky.social"] == [first_id]

    # an address the feed and site connectors would always refuse (malformed, user info, a local host) is a 400 before
    # anything is written, and a stored row that can't be read (an older install's) doesn't stop a valid setup
    for bad in ("https://[example.com/feed", "https://user@example.com/f", "https://localhost/feed", "https://a b.example.com/"):
        assert api("PUT", "/v1/media/setup", json={**SETUP, "sources": [{"kind": "feed", "name": bad}]}).status_code == 400
    with closing(MediaStore()) as store:
        store.conn.execute("INSERT INTO media_sources (id, kind, name, config_json, created_at) VALUES ('old', 'rss', 'old', "
                           "'{\"url\": \"https://[broken\"}', '2026-12-01T00:00:00+00:00')")
    fourth = api("PUT", "/v1/media/setup", json={**SETUP, **both})
    assert fourth.status_code == 200 and len(fourth.json()["sources"]) == 6 + 1


def _scheduled(store, ref, due, approved=None):
    """A queued post due at `due`, queued (so approved) at `approved`, by default when it is due."""
    from .media_fixtures import add_delivery

    account = add_delivery(store, Platform.X, ref, due.isoformat(), state="scheduled", dry_run=False)[0]
    if approved is not None:
        store.conn.execute("UPDATE media_deliveries SET created_at = ? WHERE id = ?", (approved.isoformat(), ref))
    return account


def test_a_paused_account_is_skipped_by_the_queue_until_it_is_resumed(api):
    from datetime import datetime, timedelta, timezone

    from brindle.media import queue

    class Later:
        def now(self):
            return datetime(2099, 1, 1, 12, tzinfo=timezone.utc)

    api("PUT", "/v1/media/switch", json={"enabled": True})
    now = datetime.now(timezone.utc)
    with closing(MediaStore()) as store:
        account = _scheduled(store, "stale", now - timedelta(days=3))
        _scheduled(store, "fresh-1", now - timedelta(hours=2), approved=now - timedelta(hours=3))
        _scheduled(store, "fresh-2", now - timedelta(hours=1), approved=now - timedelta(hours=3))
        # due later: approved days ago (must ask again), and approved today (keeps its slot)
        _scheduled(store, "later-old", now + timedelta(hours=3), approved=now - timedelta(days=3))
        later = now + timedelta(hours=4)
        _scheduled(store, "later-new", later, approved=now - timedelta(hours=1))

    paused = api("PUT", f"/v1/media/accounts/{account}/pause", json={"paused": True, "reason": "Holiday"}).json()
    assert paused["paused"] is True and paused["kind"] == "manual" and paused["reason"] == "Holiday"
    assert [h["title"] for h in paused["held"] + paused["more"]] == ["stale", "fresh-1", "fresh-2", "later-old", "later-new"]
    assert api("GET", "/v1/media/accounts").json()["accounts"][0]["state"] == "paused"
    assert api("GET", f"/v1/media/accounts/{account}/pause").json()["paused"] is True
    with closing(MediaStore()) as store:
        assert queue.due(store, Later()) == []         # held, even a long time from now

    # resume one at a time, asking again about what was approved over a day ago
    resumed = api("PUT", f"/v1/media/accounts/{account}/pause",
                  json={"paused": False, "mode": "one", "askAgain": True}).json()
    assert resumed["paused"] is False and (resumed["mode"], resumed["askAgain"]) == ("one", True)
    with closing(MediaStore()) as store:
        due = {r["id"]: r["due_at"] for r in store.conn.execute("SELECT id, due_at FROM media_deliveries")}
        assert "stale" not in due and "later-old" not in due     # approved over a day ago: back to awaiting approval
        for ref in ("stale", "later-old"):
            assert store.conn.execute("SELECT state FROM media_drafts WHERE id = ?", (ref,)).fetchone()[0] == "awaiting_approval"
        assert datetime.fromisoformat(due["later-new"]) == later      # still due later: not brought forward
        assert datetime.fromisoformat(due["fresh-2"]) - datetime.fromisoformat(due["fresh-1"]) >= timedelta(minutes=45)
        assert [d.id for d in queue.due(store, Later())] == ["fresh-1"]    # one at a time, the rest wait their gap
    assert api("GET", f"/v1/media/accounts/{account}/pause").json()["mode"] == "one"
    assert api("PUT", "/v1/media/accounts/nope/pause", json={"paused": True}).status_code == 404


@pytest.mark.variant("An old approval queued after a runner outage still needs fresh approval when the account resumes")
def test_resume_asks_again_by_when_it_was_approved_not_when_the_runner_queued_it(api):
    from datetime import datetime, timedelta, timezone

    from brindle.media import drafts, queue
    from brindle.media.clock import SystemClock

    from .media_fixtures import add_account, add_story

    api("PUT", "/v1/media/switch", json={"enabled": True})
    now = datetime.now(timezone.utc)
    with closing(MediaStore()) as store:
        account = add_account(store, Platform.X)
        for ref, approved in (("old", now - timedelta(days=3)), ("new", now - timedelta(hours=1))):
            add_story(store, ref, ref)
            store.conn.execute(
                "INSERT INTO media_drafts (id, account_id, platform, kind, text, stakes, state, content_hash, created_at, updated_at) "
                "VALUES (?, ?, 'x', 'post', ?, 'low', 'approved', ?, ?, ?)",
                (ref, account.id, ref, drafts.content_hash(ref), approved.isoformat(), approved.isoformat()),
            )
            store.conn.execute("UPDATE media_drafts SET source_item_ids_json = json_array(?) WHERE id = ?", (ref, ref))
            queue.schedule(store, ref, SystemClock())      # the runner queues both just now, the old one after an outage

    api("PUT", f"/v1/media/accounts/{account.id}/pause", json={"paused": True})
    api("PUT", f"/v1/media/accounts/{account.id}/pause", json={"paused": False, "mode": "all", "askAgain": True})
    assert api("POST", "/v1/media/review/drafts/old/decision", json={"action": "approve", "revision": 1}).status_code == 409
    with closing(MediaStore()) as store:
        states = dict(store.conn.execute("SELECT id, state FROM media_drafts").fetchall())
        assert states == {"old": "awaiting_approval", "new": "scheduled"}


def _launch(store, approver_role="Approver", invite=None):
    from datetime import datetime, timezone

    from .media_fixtures import add_account, add_story

    now = datetime.now(timezone.utc).isoformat()
    add_story(store, "coldframe-3", "Roadmap for 3.0", visibility="private")
    account = add_account(store, Platform.X)
    store.conn.execute(
        "INSERT INTO media_drafts (id, account_id, platform, kind, text, source_item_ids_json, stakes, state, content_hash, "
        "created_at, updated_at) VALUES ('d1', ?, 'x', 'post', 'wait', '[\"coldframe-3\"]', 'low', 'embargoed', 'h', ?, ?)",
        (account.id, now, now))
    store.conn.execute("INSERT INTO media_team (id, name, role, invite, created_at) VALUES ('noor', 'Noor', ?, ?, ?)",
                       (approver_role, invite, now))
    store.conn.execute("INSERT INTO media_team (id, name, role, created_at) VALUES ('hannah', 'Hannah', 'Owner', '0')")


def test_team_coverage_is_saved_per_person_and_checked_when_saved(api):
    api("PUT", "/v1/media/switch", json={"enabled": True})
    with closing(MediaStore()) as store:
        _launch(store)
    team = api("GET", "/v1/media/team").json()
    assert team["launch"]["id"] == "coldframe-3" and team["coverage"] is None
    assert [c["id"] for c in team["choices"]] == ["approver", "phone", "hold"]

    # an invite is a pending row, never a mail, and a pending person can't cover a launch
    invited = api("POST", "/v1/media/team/invites", json={"email": "sam@coldframe.dev"}).json()
    sam = next(p for p in invited["people"] if p["name"] == "sam@coldframe.dev")
    assert sam["pending"] is True and sam["role"] == "Viewer"
    assert api("POST", "/v1/media/team/invites", json={"email": "not-an-address"}).status_code == 400
    assert api("PUT", f"/v1/media/team/{sam['id']}/role", json={"role": "Approver"}).status_code == 200
    refused = api("PUT", "/v1/media/team/coverage", json={"launchId": "coldframe-3", "choice": "approver", "personId": sam["id"]})
    assert refused.status_code == 400
    assert api("PUT", "/v1/media/team/coverage", json={"launchId": "nope", "choice": "hold"}).status_code == 404

    saved = api("PUT", "/v1/media/team/coverage",
                json={"launchId": "coldframe-3", "choice": "approver", "personId": "noor"}).json()
    assert saved["coverage"] == {"launchId": "coldframe-3", "choice": "approver", "personId": "noor", "eligible": True}
    # reopened: still saved; and when the person stops being an approver the row says it no longer covers
    assert api("GET", "/v1/media/team").json()["coverage"]["personId"] == "noor"
    assert api("PUT", "/v1/media/team/noor/role", json={"role": "Viewer"}).json()["coverage"]["eligible"] is False

    # each choice is checked against the person named: an approver who is away, the phone for anyone but the owner,
    # hold for anyone at all
    api("PUT", "/v1/media/team/noor/role", json={"role": "Approver"})
    with closing(MediaStore()) as store:
        store.conn.execute("UPDATE media_team SET away = 'Thu 17' WHERE id = 'noor'")
    cover = lambda choice, person: api("PUT", "/v1/media/team/coverage",  # noqa: E731
                                       json={"launchId": "coldframe-3", "choice": choice, "personId": person})
    assert api("GET", "/v1/media/team").json()["coverage"]["eligible"] is False        # away since it was saved
    assert [cover("approver", "noor").status_code, cover("phone", "noor").status_code, cover("hold", "hannah").status_code,
            cover("phone", None).status_code, cover("hold", "ghost").status_code, cover("hold", "").status_code] == [400] * 6
    done = cover("phone", "hannah").json()["coverage"]
    assert (done["choice"], done["personId"], done["eligible"]) == ("phone", "hannah", True)


def test_a_cancelled_send_is_not_shown_as_coming_today(api, monkeypatch):
    api("PUT", "/v1/media/switch", json={"enabled": True})
    later = datetime(2026, 12, 16, 15).astimezone()
    hold_clock(monkeypatch, datetime(2026, 12, 16, 12))
    with closing(MediaStore()) as store:
        add_delivery(store, Platform.X, "Coldframe 2.14 is out", later.astimezone(timezone.utc).isoformat(),
                     state="approved")
        # as unscheduling and disconnecting leave it: the send cancelled and its row kept
        store.conn.execute("UPDATE media_deliveries SET state = 'cancelled'")
        store.conn.execute("UPDATE media_drafts SET state = 'skipped'")
    assert api("GET", "/v1/media/today").json()["events"] == []
