import json
from contextlib import closing
from datetime import timedelta

from brindle.daemon import routes_media, routes_media_support
from brindle.media import queue
from brindle.media.adapters.x import XAdapter
from brindle.media.store import MediaStore
from brindle.media.types import Platform

from .media_fixtures import Clock, add_account, add_delivery, add_story, assert_media_ok
from .test_api import api


def test_results_uses_engine_snapshots_for_the_receipt_and_digest(api, monkeypatch):
    clock = Clock()
    monkeypatch.setattr(routes_media_support, "SystemClock", Clock)
    sent_at = (clock.now() - timedelta(days=1)).isoformat()
    with closing(MediaStore()) as store:
        store.set_switch(True)
        account_id, _ = add_delivery(store, Platform.X, "release", sent_at)
        store.conn.execute(
            "INSERT INTO media_metrics (account_id, delivery_id, name, value, collected_at) VALUES (?, ?, ?, ?, ?)",
            (account_id, "release", "impressions", 42, clock.now().isoformat()),
        )
        sky_account, _ = add_delivery(store, Platform.BLUESKY, "sky", sent_at)
        store.conn.execute(
            "INSERT INTO media_metrics (account_id, delivery_id, name, value, collected_at) VALUES (?, ?, ?, ?, ?)",
            (sky_account, "sky", "impressions", 0, clock.now().isoformat()),
        )
        add_delivery(store, Platform.X, "simulation", sent_at, dry_run=True)

    response = api("GET", "/v1/media/results", params={"week": sent_at[:10]})
    assert_media_ok(response)
    results = response.json()
    sends = {send["id"]: send for send in results["receipts"]["sends"]}
    assert sends["release"]["stats"]["views"] == 42
    assert sends["sky"]["stats"]["views"] is None
    assert sends["simulation"]["dryRun"] and sends["simulation"]["draftId"] == "simulation"
    assert "stats" not in sends["simulation"] and "url" not in sends["simulation"]
    platforms = {row["platform"]: row for row in results["digest"]["platforms"]}
    assert platforms["x"]["views"] == 42 and platforms["x"]["posts"] == 1
    assert platforms["bluesky"]["views"] is None
    week = results["digest"]["week"]
    assert_media_ok(api("PUT", f"/v1/media/results/digest/{week}", json={"decision": "taken"}))
    assert_media_ok(api("PUT", f"/v1/media/results/digest/{week}", json={"read": True}))
    saved = api("GET", "/v1/media/results", params={"week": week})
    assert_media_ok(saved)
    assert saved.json()["digest"]["read"] is True
    assert saved.json()["digest"]["decision"] == "taken"


def test_release_now_queues_the_launch_only_once(api, monkeypatch):
    monkeypatch.setattr(routes_media_support, "SystemClock", Clock)
    stamp = Clock().now().isoformat()
    with closing(MediaStore()) as store:
        store.set_switch(True)
        account = add_account(store, Platform.X)
        for source in ("launch", "other"):
            rule = {"text": "After release v2.0", "mode": "after_event",
                    "unlock": {"kind": "release_published", "ref": "v2.0"}}
            add_story(store, source, "The update is ready.", visibility="private", rule=json.dumps(rule))
            store.conn.execute(
                """INSERT INTO media_drafts (id, account_id, platform, kind, text, source_item_ids_json,
                                             stakes, state, content_hash, created_at, updated_at)
                   VALUES (?, ?, 'x', 'post', 'The update is ready.', ?, 'high', 'embargoed', ?, ?, ?)""",
                (source, account.id, json.dumps([source]), source, stamp, stamp),
            )

    response = api("POST", "/v1/media/launches/launch/check")
    assert_media_ok(response)
    assert response.json()["release"]["state"] == "waiting"
    assert response.json()["posts"][0]["status"] == "held"
    for _ in range(2):
        response = api("POST", "/v1/media/launches/launch/release")
        assert_media_ok(response)
        assert response.json()["posts"][0]["status"] == "scheduled"
    response = api("GET", "/v1/media/launches/held")
    assert_media_ok(response)
    launches = {launch["id"]: launch for launch in response.json()["launches"]}
    assert launches["other"]["release"]["state"] == "waiting"
    assert launches["launch"]["release"]["state"] == "out"
    with closing(MediaStore()) as store:
        assert [row["draft_id"] for row in store.conn.execute("SELECT draft_id FROM media_deliveries")] == ["launch"]
        assert [receipt.draft_id for receipt in queue.send_due(store, Clock(), {account.id: XAdapter()})] == ["launch"]
        store.conn.execute(
            "INSERT INTO media_events (id, kind, source_id, ref, happened_at) VALUES (?, ?, ?, ?, ?)",
            ("release-event", "release_published", "other", "2.0", stamp),
        )
    checked = api("POST", "/v1/media/launches/other/check")
    assert_media_ok(checked)
    assert checked.json()["release"]["state"] == "out"


def test_dates_put_stories_in_launches_before_any_drafts_exist(api, monkeypatch):
    monkeypatch.setattr(routes_media, "SystemClock", Clock)
    monkeypatch.setattr(routes_media_support, "SystemClock", Clock)
    future = Clock().now() + timedelta(days=2)
    with closing(MediaStore()) as store:
        store.set_switch(True)
        add_story(store, "feed", "An upcoming event.")
        add_story(store, "embargo", "A dated embargo.", rule=json.dumps({
            "text": f"After {future.date()}", "mode": "after_event",
            "unlock": {"kind": "date", "ref": future.date().isoformat()},
        }))
        past = (Clock().now() - timedelta(days=1)).date().isoformat()
        add_story(store, "past", "An expired embargo.", rule=json.dumps({
            "text": f"After {past}", "mode": "after_event", "unlock": {"kind": "date", "ref": past},
        }))
        add_story(store, "release", "An upcoming release.", rule=json.dumps({
            "text": "After release v2.0", "mode": "after_event",
            "unlock": {"kind": "release_published", "ref": "v2.0"},
        }))
        store.conn.execute("UPDATE media_source_items SET published_at = ? WHERE source_id = 'feed'",
                           (future.isoformat(),))
        account = add_account(store, Platform.X)

    launches = {launch["id"]: launch for launch in api("GET", "/v1/media/launches/held").json()["launches"]}
    # A story that only carries a date is offered on Today; it is not a launch until set up or written for.
    assert set(launches) == {"embargo"}
    assert [offer["id"] for offer in api("GET", "/v1/media/today").json()["launchOffers"]] == ["feed"]
    assert all(launch["dateLabel"] and launch["release"]["state"] == "waiting" for launch in launches.values())
    saved = api("POST", "/v1/media/launches/feed/slots", json={
        "text": "An upcoming event.", "date": future.date().isoformat(),
        "status": "draft", "slots": [{"accountId": account.id, "dueAt": future.isoformat()}],
    })
    assert_media_ok(saved)
    launch = api("POST", "/v1/media/launches/feed/check").json()
    assert [post["id"] for post in launch["posts"]] == [saved.json()["id"]]
    thread = api("POST", "/v1/media/launches/release/slots", json={
        "text": "An upcoming release.", "thread": ["More details."], "date": future.date().isoformat(),
        "status": "scheduled", "slots": [{"accountId": account.id, "dueAt": future.isoformat()}],
    })
    assert_media_ok(thread)
    launches = {launch["id"]: launch for launch in api("GET", "/v1/media/launches/held").json()["launches"]}
    [post] = launches["release"]["posts"]
    assert (post["id"], post["status"]) == (thread.json()["id"], "draft")
    checked = api("POST", "/v1/media/launches/release/check")
    assert_media_ok(checked)
    assert checked.json()["posts"] == [post]

    monkeypatch.setattr(Clock, "now", lambda self: future + timedelta(days=1))
    launches = api("GET", "/v1/media/launches/held").json()["launches"]
    assert {launch["id"] for launch in launches} == {"release"}
    assert api("POST", "/v1/media/launches/feed/check").status_code == 404
    calendar = api("GET", "/v1/media/calendar").json()
    assert any(post["id"] == saved.json()["id"] for post in calendar["posts"])


def test_reconciling_a_missing_post_reuses_its_paced_delivery(api, monkeypatch):
    monkeypatch.setattr(routes_media_support, "SystemClock", Clock)
    now = Clock().now()
    with closing(MediaStore()) as store:
        store.set_switch(True)
        add_delivery(store, Platform.X, "published", now.isoformat())
        add_delivery(store, Platform.X, "unclear", now.isoformat(), state="reconcile_required")
        store.conn.execute("UPDATE media_drafts SET state = 'scheduled' WHERE id = 'unclear'")

    url = "/v1/media/results/receipts/unclear/reconciliation"
    response = api("PUT", url, json={"answer": "missing"})
    assert_media_ok(response)
    assert response.json()["state"] == "held"
    assert api("PUT", url, json={"answer": "missing"}).status_code == 409
    with closing(MediaStore()) as store:
        [delivery] = store.conn.execute("SELECT id, state, due_at FROM media_deliveries WHERE draft_id = 'unclear'")
        assert delivery["id"] == "unclear" and delivery["state"] == "deferred"
        assert delivery["due_at"] >= (now + timedelta(minutes=45)).isoformat()
