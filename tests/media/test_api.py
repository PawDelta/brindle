"""The daemon's Media endpoints: the switch round-trip and the app's three screens' data."""

import json
from contextlib import closing

import pytest
from starlette.testclient import TestClient

from brindle.daemon.app import build_app
from brindle.media.store import MediaStore
from brindle.media.types import Platform

from .media_fixtures import add_account, add_delivery

TOKEN = "t" * 43
BEARER = {"Authorization": f"Bearer {TOKEN}"}


@pytest.fixture
def api():
    client = TestClient(build_app(TOKEN, port=8123))
    return lambda method, path, **kw: client.request(method, path, headers=BEARER, **kw)


def test_switch_round_trips_through_the_engines_own_setting(api):
    assert api("GET", "/v1/media/switch").json() == {"enabled": False}
    # off: the screens read empty and nothing is written to disk
    assert api("GET", "/v1/media/sources").json()["sources"] == []
    assert not MediaStore().exists()
    assert api("PUT", "/v1/media/switch", json={"enabled": True}).json() == {"enabled": True}
    assert MediaStore().switched_on()          # the engine's marker, the one `brindle media on` writes
    assert api("GET", "/v1/media/switch").json() == {"enabled": True}
    assert api("PUT", "/v1/media/switch", json={"enabled": "yes"}).status_code == 400
    assert api("PUT", "/v1/media/switch", json={"enabled": False}).json() == {"enabled": False}
    assert not MediaStore().switched_on()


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


def test_today_lists_the_days_deliveries(api):
    from datetime import datetime, timezone

    api("PUT", "/v1/media/switch", json={"enabled": True})
    stamp = datetime.now(timezone.utc).replace(hour=10, minute=30).isoformat()
    with closing(MediaStore()) as store:
        add_delivery(store, Platform.X, "Coldframe 2.14 is out", stamp, state="sent")
    today = api("GET", "/v1/media/today").json()
    [post] = today["posts"]
    assert post["title"] == "Coldframe 2.14 is out" and post["slots"][0]["time"] == "10:30"
    assert today["sentToday"] == 1 and today["events"][0]["done"] is True


def test_sent_today_counts_by_sent_at_and_a_stale_rule_write_is_refused(api):
    from datetime import datetime, timedelta, timezone

    api("PUT", "/v1/media/switch", json={"enabled": True})
    now = datetime.now(timezone.utc)
    with closing(MediaStore()) as store:
        # due yesterday, sent today: counted; due today, not yet sent: not
        add_delivery(store, Platform.X, "late", (now - timedelta(days=1)).isoformat(), state="sent")
        store.conn.execute("UPDATE media_deliveries SET sent_at = ? WHERE id = 'late'", (now.isoformat(),))
        add_delivery(store, Platform.BLUESKY, "pending", now.isoformat(), state="scheduled")
        store.conn.execute(
            "INSERT INTO media_sources (id, kind, name, visibility, created_at) "
            "VALUES ('s1', 'github', 'r', 'public', '2026-12-01T00:00:00+00:00')")
    assert api("GET", "/v1/media/today").json()["sentToday"] == 1

    # another window already changed the rule: a write based on the old one is refused, and the new one stands
    assert api("PUT", "/v1/media/sources/s1/rule", json={"rule": "Background only", "was": "Quote freely"}).status_code == 200
    stale = api("PUT", "/v1/media/sources/s1/rule", json={"rule": "Ask me each time", "was": "Quote freely"})
    assert stale.status_code == 409
    assert api("GET", "/v1/media/sources").json()["sources"][0]["rule"] == "Background only"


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
