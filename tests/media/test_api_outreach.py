import json
from contextlib import closing
from datetime import datetime

from brindle.media.drafts import content_hash
from brindle.media.store import MediaStore
from brindle.media.types import Platform

from .media_fixtures import Clock, add_account, assert_media_ok
from .test_api import api


def _target(target="target", *, warm=True, channels=("replies", "listening")):
    with closing(MediaStore()) as store:
        store.set_switch(True)
        account = Platform.X.value
        if store.conn.execute("SELECT 1 FROM media_accounts WHERE id = ?", (account,)).fetchone() is None:
            add_account(store, Platform.X)
        stamp = Clock().now().isoformat()
        reply = f"See the CSV export instructions, {target}."
        store.conn.execute(
            "INSERT INTO media_drafts "
            "(id, account_id, platform, kind, text, stakes, state, target, content_hash, created_at, updated_at, warm) "
            "VALUES (?, ?, 'x', 'reply', ?, 'low', 'awaiting_approval', ?, ?, ?, ?, ?)",
            (f"draft-{target}", account, reply, f"remote-{target}", content_hash(reply), stamp, stamp, warm),
        )
        store.conn.execute(
            "INSERT INTO media_outreach_targets "
            "(id, account_id, external_id, handle, text, channels_json, draft_id, discovered_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (target, account, f"remote-{target}", "@reader", "Can I export CSV?",
             json.dumps(channels), f"draft-{target}", stamp),
        )


def test_skipping_a_target_resolves_it_across_replies_and_listening(api):
    _target()
    before = api("GET", "/v1/media/outreach")
    assert_media_ok(before)
    [reply] = before.json()["replies"]
    [lead] = before.json()["leads"]
    assert reply["target"] == lead["target"] == "target"
    resolved = api("POST", "/v1/media/outreach/targets/target/decision",
                   json={"action": "skip", "revision": reply["draft"]["revision"]})
    assert_media_ok(resolved)
    after = resolved.json()
    assert after["replies"] == after["leads"] == []
    assert [entry["id"] for entry in after["setAside"]] == ["target"]


def test_edited_reply_queues_its_new_revision_and_a_stale_decision_leaves_it_alone(api, monkeypatch):
    monkeypatch.setattr("brindle.daemon.routes_media_support.SystemClock", Clock)
    _target()
    path = "/v1/media/outreach/targets/target/decision"
    text = "You can export CSV from Reports."
    assert api("POST", path, json={"action": "sent", "revision": 1}).status_code == 409
    assert api("POST", path, json={"action": "edit", "revision": 2, "text": text}).status_code == 409
    response = api("POST", path, json={"action": "edit", "revision": 1, "text": text})
    assert_media_ok(response)
    assert response.json()["replies"] == []
    assert response.json()["pacing"][0].get("next")
    assert api("POST", path, json={"action": "approve", "revision": 1}).status_code == 409
    _target("second")
    assert_media_ok(api("POST", "/v1/media/outreach/targets/second/decision",
                        json={"action": "approve", "revision": 1}))
    with closing(MediaStore()) as store:
        first, second = store.conn.execute(
            "SELECT draft_id, revision, text, due_at FROM media_deliveries ORDER BY due_at"
        )
        assert (first["draft_id"], first["revision"], first["text"]) == ("draft-target", 2, text)
        assert second["draft_id"] == "draft-second"
        assert datetime.fromisoformat(second["due_at"]) > datetime.fromisoformat(first["due_at"])
        draft = store.conn.execute("SELECT state, content_hash FROM media_drafts WHERE id = 'draft-target'").fetchone()
        assert tuple(draft) == ("scheduled", content_hash(text))


def test_handoff_records_the_sent_revision_without_creating_a_delivery(api):
    _target(warm=False, channels=("listening", "outreach"))
    path = "/v1/media/outreach/targets/target/decision"
    handed = api("POST", path, json={"action": "approve", "revision": 1})
    assert_media_ok(handed)
    [lead] = handed.json()["leads"]
    assert lead["draft"]["youSend"]
    text = "CSV is available under Reports."
    sent = api("POST", path, json={"action": "sent", "revision": lead["draft"]["revision"], "text": text})
    assert_media_ok(sent)
    assert sent.json()["leads"] == sent.json()["prospects"] == []
    assert [entry["id"] for entry in sent.json()["closed"]] == ["target"]
    with closing(MediaStore()) as store:
        assert store.conn.execute("SELECT count(*) FROM media_deliveries").fetchone()[0] == 0
        assert tuple(store.conn.execute("SELECT text, state, revision FROM media_drafts").fetchone()) == (text, "sent", 2)


def test_inbox_offer_materializes_a_rule_and_repeated_accept_keeps_it_switched_off(api):
    path = "/v1/media/automation"
    api("PUT", "/v1/media/switch", json={"enabled": False})
    assert api("GET", path).json()["offers"] == []
    assert api("POST", f"{path}/offers/thanks/decision", json={"decision": "accepted"}).status_code == 409
    assert not MediaStore().exists()
    with closing(MediaStore()) as store:
        store.set_switch(True)
        account = add_account(store, Platform.BLUESKY)
        offer = {"title": "Allow thank-yous?", "when": "09:00", "examples": [], "more": 0,
                 "sends": ["Thanks"], "asks": ["Questions"], "rule_group": "Replies",
                 "rule_name": "Thank people", "rule_applies": "Replies to thanks"}
        for key in ("thanks", "other"):
            store.conn.execute("INSERT INTO media_automation_offers (id, account_id, offer_json) VALUES (?, ?, ?)",
                               (key, account.id, json.dumps(offer)))

    def inbox_offers():
        response = api("GET", "/v1/inbox")
        assert_media_ok(response)
        return {item["request_id"]: item["media_offer"] for item in response.json() if item["kind"] == "media_offer"}

    assert set(inbox_offers()) == {"thanks", "other"}
    decision = f"{path}/offers/thanks/decision"
    accepted = api("POST", decision, json={"decision": "accepted"})
    assert_media_ok(accepted)
    [rule] = accepted.json()["rules"]
    assert inbox_offers().keys() == {"other"}
    declined = api("POST", f"{path}/offers/other/decision", json={"decision": "declined"})
    assert_media_ok(declined)
    assert declined.json()["rules"] == [rule]
    assert inbox_offers() == {}
    changed = api("PUT", f"{path}/rules/{rule['id']}", json={"enabled": False})
    assert_media_ok(changed)
    assert accepted.json()["rules"][0]["state"] == "on"
    assert changed.json()["rules"][0]["state"] == "off"
    assert api("POST", decision, json={"decision": "accepted"}).json() == api("GET", path).json() == changed.json()
