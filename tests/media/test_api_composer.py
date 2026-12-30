import json
from contextlib import closing
from datetime import datetime, timedelta, timezone

from brindle.media import composer, entry, networks, queue
from brindle.media.drafts import WriterOutput
from brindle.media.store import MediaStore
from brindle.media.types import Platform, Stakes

from .test_api import api  # noqa: F401
from .test_queue import FakeClock


class Fake:
    """A rewriter whose answer is the post cut to the limit it was given, so the limit is observable."""

    def __init__(self, answer=None, *, cut=False):
        self.answer, self.cut = answer, cut

    def rewrite(self, text, request, platform, max_chars):
        if self.cut:
            return text if max_chars is None else text[:max_chars]
        return self.answer


def test_unposted_source_items_are_listed_and_drafted_one_at_a_time(api, monkeypatch):
    with closing(MediaStore()) as store:
        assert entry.unposted_items(store, FakeClock(datetime.now(timezone.utc)))["items"] == []
        assert not store.exists()
        store.set_switch(True)
        store.conn.execute("INSERT INTO media_sources (id, kind, name, config_json, visibility, created_at) "
                           "VALUES ('s', 'website', 'Blog', '{}', 'public', '2026-01-01')")
        for item in ('one', 'two'):
            store.conn.execute("INSERT INTO media_source_items (id, source_id, external_id, kind, title, text, "
                               "visibility, fetched_at) VALUES (?, 's', ?, 'page', ?, ?, 'public', '2026-01-01')",
                               (item, item, item, f'{item} is ready.'))
        store.conn.commit()
        store.set_switch(False)
        assert api('GET', '/v1/media/composer/unposted').json()['items'] == []
        store.set_switch(True)
    monkeypatch.setattr(entry.ModelDraftWriter, 'write',
                        lambda self, request: WriterOutput(request.quotable[0].text, Stakes.LOW))
    items = api('GET', '/v1/media/composer/unposted').json()['items']
    assert {item['id'] for item in items} == {'one', 'two'}
    drafted = api('POST', '/v1/media/sources/s/draft', json={'itemId': 'two'}).json()
    assert drafted['sourceItemIds'] == ['two']
    assert drafted['text'] == 'two is ready.'
    saved = api('POST', '/v1/media/calendar/drafts', json={
        **drafted, 'date': '2026-01-01', 'status': 'draft', 'slots': [],
    })
    assert saved.status_code == 200
    assert [item['id'] for item in api('GET', '/v1/media/composer/unposted').json()['items']] == ['one']
    # A second window that drafted the same item is refused; a duplicate of the post is not.
    again = {**drafted, 'date': '2026-01-01', 'status': 'draft', 'slots': []}
    assert api('POST', '/v1/media/calendar/drafts', json={**again, 'unposted': True}).status_code == 409
    assert api('POST', '/v1/media/calendar/drafts', json=again).status_code == 200
    with closing(MediaStore()) as store:
        store.conn.execute('UPDATE media_sources SET rule_json = ?',
                           (json.dumps({'text': 'Background only', 'mode': 'background_only'}),))
        store.conn.commit()
    item = api('GET', '/v1/media/composer/unposted').json()['items'][0]
    assert item['reason']
    assert api('POST', '/v1/media/sources/s/draft', json={'itemId': 'one'}).status_code == 409
    with closing(MediaStore()) as store:
        store.conn.execute('UPDATE media_sources SET rule_json = ?',
                           (json.dumps({'text': 'Numbers only', 'mode': 'quote_freely',
                                        'exclusions': ['all_but_numbers']}),))
        store.conn.execute("UPDATE media_source_items SET title = 'Secret 42' WHERE id = 'one'")
        store.conn.commit()
    assert api('GET', '/v1/media/composer/unposted').json()['items'][0]['title'] == '42'
    with closing(MediaStore()) as store:
        store.conn.execute("INSERT INTO media_accounts (id, platform, handle, created_at) VALUES ('a', 'x', 'a', '2026-01-01')")
        store.conn.execute("INSERT INTO media_drafts (id, account_id, platform, kind, text, source_item_ids_json, "
                           "stakes, state, content_hash, created_at, updated_at) "
                           "VALUES ('d', 'a', 'x', 'post', 'x', '[\"one\"]', 'low', 'sent', 'h', '2026-01-01', '2026-01-01')")
        store.conn.execute("INSERT INTO media_source_items (id, source_id, external_id, kind, title, text, visibility, fetched_at) "
                           "VALUES ('email', 's', 'email', 'page', 'Email', 'text', 'public', '2026-01-01')")
        store.conn.execute("INSERT INTO media_email_accounts (id, provider, created_at) VALUES ('mail', 'local', '2026-01-01')")
        store.conn.execute("INSERT INTO media_email_drafts (id, account_id, subject, blocks_json, source_item_ids_json, "
                           "state, content_hash, created_at, updated_at) VALUES "
                           "('e', 'mail', 'subject', '[]', '[\"email\"]', 'awaiting_approval', 'h', '2026-01-01', '2026-01-01')")
        store.conn.commit()
    assert api('GET', '/v1/media/composer/unposted').json()['items'] == []


def test_unposted_items_that_can_be_drafted_are_not_crowded_out_by_blocked_ones(api):
    with closing(MediaStore()) as store:
        store.set_switch(True)
        for source, rule in (("open", None), ("held", {"text": "Background only", "mode": "background_only"})):
            store.conn.execute("INSERT INTO media_sources (id, kind, name, config_json, visibility, rule_json, created_at) "
                               "VALUES (?, 'website', ?, '{}', 'public', ?, '2026-01-01')",
                               (source, source, rule and json.dumps(rule)))
        held = [(f"held{n}", "held", f"2026-02-0{n}") for n in range(1, 7)]
        for item, source, fetched in [("older", "open", "2026-01-01"), *held]:
            store.conn.execute("INSERT INTO media_source_items (id, source_id, external_id, kind, title, text, "
                               "visibility, fetched_at) VALUES (?, ?, ?, 'page', ?, 'text', 'public', ?)",
                               (item, source, item, item, fetched))
        store.conn.commit()
    items = api("GET", "/v1/media/composer/unposted").json()["items"]
    assert [item["id"] for item in items] == ["held6", "held5", "held4", "held3", "older"]
    assert [bool(item["reason"]) for item in items] == [True, True, True, True, False]


def test_networks_answer_from_the_engine_table_so_a_new_network_needs_no_app_change(api, monkeypatch):
    rules = networks.NetworkRules(
        77, networks.MediaNeed.REQUIRED, frozenset({networks.MediaKind.VIDEO}), name="Xtra",
        specs={networks.MediaKind.VIDEO: networks.MediaSpec(min_seconds=4, length_required=True)}, title_max=9,
        caption_links=False, max_hashtags=7,
    )
    monkeypatch.setitem(networks.RULES, Platform.X, rules)
    table = api("GET", "/v1/media/networks").json()["networks"]
    assert table["x"] == {
        "name": "Xtra", "maxChars": 77, "need": "required", "kinds": ["video"], "maxItems": 1,
        "specs": {"video": {"minSeconds": 4, "lengthRequired": True}},
        "titleMax": 9, "titleRequired": False, "takesThread": False, "formats": ["post"],
        "captionLinks": False, "maxHashtags": 7,
    }
    assert table["bluesky"]["takesThread"] is True


def test_ask_cuts_to_the_limit_of_the_network_it_is_asked_about(api, monkeypatch):
    with closing(MediaStore()) as store:
        store.set_switch(True)
    monkeypatch.setattr(composer, "ModelRewriter", lambda: Fake(cut=True))
    long = "A new roast has arrived at the shop. " * 20
    body = {"text": long, "request": "Make it shorter"}
    on_x = api("POST", "/v1/media/composer/ask", json={**body, "platform": "x"})
    assert on_x.status_code == 200 and len(on_x.json()["text"]) == 280
    assert api("POST", "/v1/media/composer/ask", json=body).json()["text"] == long


def test_ask_refuses_a_missing_request_while_media_is_off_and_a_model_that_has_nothing(api, monkeypatch):
    body = {"text": "A new roast.", "request": "Make it shorter"}
    api("PUT", "/v1/media/switch", json={"enabled": False})
    assert api("POST", "/v1/media/composer/ask", json=body).status_code == 409
    with closing(MediaStore()) as store:
        store.set_switch(True)
    monkeypatch.setattr(composer, "ModelRewriter", lambda: Fake(None))
    assert api("POST", "/v1/media/composer/ask", json={**body, "request": " "}).status_code == 400
    assert api("POST", "/v1/media/composer/ask", json=body).status_code == 503


def test_a_draft_from_a_source_is_written_from_what_it_holds(api, monkeypatch):
    with closing(MediaStore()) as store:
        store.set_switch(True)
        store.conn.execute("INSERT INTO media_sources (id, kind, name, config_json, visibility, created_at) "
                           "VALUES ('s', 'website', 'Blog', '{}', 'public', '2026-01-01T00:00:00+00:00')")
        store.conn.execute("INSERT INTO media_source_items (id, source_id, external_id, kind, title, text, "
                           "visibility, fetched_at) VALUES ('i', 's', 'e', 'page', 'Roast', "
                           "'A new roast has arrived.', 'public', '2026-01-01T00:00:00+00:00')")
        store.conn.commit()

    def echo(self, request):
        return WriterOutput(request.quotable[0].text, Stakes.LOW)

    monkeypatch.setattr(entry.ModelDraftWriter, "write", echo)
    answer = api("POST", "/v1/media/sources/s/draft", json={})
    assert answer.status_code == 200, answer.text
    assert answer.json()["text"] == "A new roast has arrived."
    assert api("POST", "/v1/media/sources/none/draft", json={}).status_code == 409

    with closing(MediaStore()) as store:
        store.conn.execute("UPDATE media_sources SET rule_json = ?", (json.dumps({
            "text": "After launch", "mode": "after_event", "unlock": {"kind": "date", "ref": "2020-01-01"},
        }),))
        store.conn.commit()
    unlocked = api("POST", "/v1/media/sources/s/draft", json={}).json()
    assert api("POST", "/v1/media/calendar/drafts", json={
        **unlocked, "date": "2026-01-01", "status": "draft", "slots": [],
    }).status_code == 200

    def set_rule(mode):
        with closing(MediaStore()) as store:
            store.conn.execute("UPDATE media_sources SET rule_json = ?",
                               (json.dumps({"text": "r", "mode": mode}),))
            store.conn.commit()

    def invent(self, request):
        return WriterOutput("We cut all prices in half.", Stakes.LOW)

    def change_rule(self, request):
        set_rule("background_only")
        return echo(self, request)

    for write in (invent, change_rule):
        monkeypatch.setattr(entry.ModelDraftWriter, "write", write)
        assert api("POST", "/v1/media/sources/s/draft", json={}).status_code == 409, write.__name__
    set_rule("ask")
    monkeypatch.setattr(entry.ModelDraftWriter, "write", echo)
    assert api("POST", "/v1/media/sources/s/draft", json={}).status_code == 409


def test_a_source_draft_does_not_go_out_after_its_rule_tightens(api, monkeypatch):
    day = (datetime.now(timezone.utc) + timedelta(days=3)).date().isoformat()
    # past the post's day, and at midday: outside posting hours the queue defers before it rechecks anything
    later = FakeClock((datetime.now(timezone.utc) + timedelta(days=10)).replace(hour=12))
    with closing(MediaStore()) as store:
        store.set_switch(True)
        store.conn.execute("INSERT INTO media_sources (id, kind, name, config_json, visibility, created_at) "
                           "VALUES ('s', 'website', 'Blog', '{}', 'public', '2026-01-01T00:00:00+00:00')")
        store.conn.execute("INSERT INTO media_source_items (id, source_id, external_id, kind, title, text, link, "
                           "visibility, fetched_at) VALUES ('i', 's', 'e', 'page', 'Roast', "
                           "'A new roast has arrived.\nhttps://fernhill.coffee/roast', "
                           "'https://fernhill.coffee/roast', 'public', '2026-01-01T00:00:00+00:00')")
        store.conn.execute("INSERT INTO media_accounts (id, platform, handle, created_at) "
                           "VALUES ('a', 'x', 'shop', '2026-01-01T00:00:00+00:00')")
        store.conn.commit()

    def change(sql, *params):
        with closing(MediaStore()) as store:
            store.conn.execute(sql, params)
            store.conn.commit()

    monkeypatch.setattr(entry.ModelDraftWriter, "write",
                        lambda self, request: WriterOutput(request.quotable[0].text, Stakes.LOW))
    drafted = api("POST", "/v1/media/sources/s/draft", json={}).json()
    first = {**drafted, "date": day, "status": "draft", "slots": []}
    change("UPDATE media_sources SET rule_json = ?", json.dumps({"text": "Numbers only", "mode": "quote_freely",
                                                                  "exclusions": ["all_but_numbers"]}))
    assert api("POST", "/v1/media/calendar/drafts", json=first).status_code == 400
    change("UPDATE media_sources SET rule_json = ?", json.dumps({"text": "Ask first", "mode": "ask_each_time"}))
    refused = api("POST", "/v1/media/calendar/drafts", json=first)
    assert refused.status_code == 400
    change("UPDATE media_sources SET rule_json = NULL")
    body = {"text": "Our new roast costs 42 dollars.", "date": day,
            "status": "draft", "slots": [{"accountId": "a"}]}
    assert api("POST", "/v1/media/calendar/drafts", json={**body, "sourceItemIds": drafted["sourceItemIds"]}).status_code == 400
    saved = api("POST", "/v1/media/calendar/drafts", json={**drafted, **body}).json()

    def save(status):
        nonlocal saved
        # no sourceItemIds: leaving them out of a later save must not drop them
        answer = api("PUT", f"/v1/media/calendar/drafts/{saved['id']}",
                     json={**body, "status": status, "revision": saved["revision"]})
        if answer.status_code == 200:
            saved = answer.json()
        return answer

    assert save("scheduled").status_code == 200
    # the drafted words carry the story's own link, which the rule never took away
    body["text"] = drafted["text"]
    assert save("scheduled").status_code == 200
    body["text"] = "Our new roast costs 42 dollars."
    assert save("scheduled").status_code == 200
    change("UPDATE media_sources SET rule_json = ?", json.dumps({"text": "Numbers only", "mode": "quote_freely",
                                                                  "exclusions": ["all_but_numbers"]}))
    with closing(MediaStore()) as store:
        assert queue.due(store, later) == []                                             # held at delivery
        assert store.conn.execute("SELECT d.state FROM media_drafts d JOIN media_calendar_slots s "
                                  "ON s.draft_id = d.id").fetchone()[0] == "embargoed"
    assert save("scheduled").status_code == 409                                          # and refused at scheduling

    # Drafting again from the source, under the rule it has now, lets the post go out.
    change("UPDATE media_source_items SET text = 'Sold 42 bags.'")
    again = api("POST", "/v1/media/sources/s/draft", json={}).json()
    old_words = {**body, "sourceItemIds": again["sourceItemIds"], "sourceRules": again["sourceRules"]}
    body = old_words
    assert save("scheduled").status_code == 409                                          # not for the words it had
    body = {**old_words, "text": again["text"]}
    assert save("draft").status_code == 200
    assert save("scheduled").status_code == 200

    # The next draft may come from a newer item of the source: the rule it is written under covers the older one too.
    change("UPDATE media_sources SET rule_json = NULL")
    change("INSERT INTO media_source_items (id, source_id, external_id, kind, title, text, visibility, fetched_at) "
           "VALUES ('new', 's', 'new', 'page', 'Tea', 'Tea is here.', 'public', '2026-01-02T00:00:00+00:00')")
    newer = api("POST", "/v1/media/sources/s/draft", json={}).json()
    assert newer["sourceItemIds"] == ["new"]
    body = {**body, **newer}
    assert save("scheduled").status_code == 200
