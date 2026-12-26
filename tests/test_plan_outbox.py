"""A shared reader's pending changes survive separate daemon requests."""

import json
import os
from concurrent.futures import ThreadPoolExecutor
from threading import Event
from types import SimpleNamespace
from uuid import uuid4

import pytest

from brindle import plan_outbox
from brindle.pro import analysis_docs, shared_docs, shared_reader
from brindle.redact import REDACTED, mask_data
from test_pro_remote_learning import login_as
from brindle.pro.auth import TransportError
from pro_fixtures import backend, pro_env, signing_key  # noqa: F401
from test_shared_reader import DESIGN, ROUTE, SECTION, app, lib  # noqa: F401


@pytest.fixture(autouse=True)
def delivery_jobs(monkeypatch):
    jobs = []
    monkeypatch.setattr(shared_reader, "_spawn_delivery", jobs.append, raising=False)
    monkeypatch.setattr(shared_reader, "_draining", set(), raising=False)
    return jobs


@pytest.mark.variant("opening a shared plan must render while a queued Library change is still pending")
def test_shared_plan_opens_before_queued_vote_is_delivered(app, lib, delivery_jobs):
    login_as(lib.calls, analysis_docs._session()[1], features=("analysis_docs",))
    route = f"POST {DESIGN}/votes"
    send = lib.calls.routes[route]

    def offline(*_):
        raise TransportError("offline", network="offline")

    started, release = Event(), Event()

    def held_write(*args):
        started.set()
        assert release.wait(5)
        return send(*args)

    lib.calls.routes[route] = offline
    body = {"client_id": "pick", "rev": 1, "decision": "d1", "option": "b"}
    assert app.post(f"{ROUTE}/votes", json=body).json()["outbox"][0]["state"] == "waiting"

    lib.calls.routes[route] = send
    response = app.get(ROUTE)
    assert response.is_success
    doc = response.json()
    assert doc["sections"]
    assert doc["outbox"][0]["state"] == "waiting"
    assert not lib.votes

    lib.calls.routes[route] = held_write
    job, = delivery_jobs
    with ThreadPoolExecutor(max_workers=1) as pool:
        running = pool.submit(job)
        try:
            assert started.wait(5)
            assert app.get(ROUTE).json()["outbox"][0]["state"] == "waiting"
            assert delivery_jobs == [job]
        finally:
            release.set()
        running.result()
    doc = app.get(ROUTE).json()
    assert doc["decisions"][0]["confirmed"] == "b"
    assert doc["outbox"][0]["state"] == "sent"


@pytest.mark.variant("a read taken before a vote was attempted cannot confirm that vote")
def test_shared_read_cannot_confirm_a_later_refused_vote(app, lib, delivery_jobs):
    route = f"POST {DESIGN}/votes"

    def offline(*_):
        raise TransportError("offline", network="offline")

    lib.votes["d1"] = {"a": ["user_1"]}
    lib.calls.routes[route] = offline
    body = {"client_id": "earlier", "rev": 1, "decision": "d1", "option": "b"}
    assert app.post(f"{ROUTE}/votes", json=body).json()["outbox"][0]["state"] == "waiting"
    assert app.get(ROUTE).json()["decisions"][0]["confirmed"] == "a"
    job, = delivery_jobs

    lib.votes["d1"] = {"b": ["user_1"]}
    later = {**body, "client_id": "later", "option": "a"}
    assert app.post(f"{ROUTE}/votes", json=later).json()["outbox"][-1]["state"] == "waiting"
    lib.calls.routes[route] = lambda *_: (409, {"error": "stale"})
    assert app.post(f"{ROUTE}/votes", json=later).json()["outbox"][-1]["state"] == "unconfirmed"

    job()
    doc = app.get(ROUTE).json()
    assert doc["decisions"][0]["confirmed"] == "b"
    assert doc["outbox"][-1]["state"] == "unconfirmed"


def test_offline_comment_sent_once(app, lib, db, monkeypatch):
    now = 100.0
    monkeypatch.setattr(plan_outbox, "time", SimpleNamespace(time=lambda: now))
    login_as(lib.calls, analysis_docs._session()[1], features=("analysis_docs",))
    route = f"POST {DESIGN}/comments"
    send = lib.calls.routes[route]
    features = ["comment_idempotency"]
    lib.calls.routes[f"GET {DESIGN}"] = lambda *_: (200, {**lib.view(), "features": features})
    client_id = uuid4().hex
    body = {"client_id": client_id, "rev": 1, "anchor": SECTION, "text": "Which VM?"}
    offline = True

    def library_write(form, headers):
        if not features or form.get("idempotency_key") != body["client_id"]:
            return 422, {"error": "invalid_key"}
        if offline:
            raise TransportError("offline", network="offline")
        return send(form, headers)

    lib.calls.routes[route] = library_write
    waiting = app.post(f"{ROUTE}/comments", json=body)
    assert waiting.is_success
    assert waiting.json()["outbox"][0]["state"] == "waiting"

    offline = False
    features.clear()
    shared_docs.sync_open(db)
    assert not lib.threads
    features.append("comment_idempotency")
    shared_docs.sync_open(db)
    assert len(lib.threads) == 1
    now += 30
    delivered = app.get(ROUTE).json()
    assert [(r["client_id"], r["state"]) for r in delivered.get("outbox", [])] == [(client_id, "sent")]
    assert [thread["text"] for thread in delivered["threads"]] == ["Which VM?"]
    # The app discarded that response when a newer visibility read superseded it.
    now += 30
    accepted = app.get(ROUTE).json()
    assert accepted.get("outbox") == delivered["outbox"]
    assert app.post(f"{ROUTE}/receipts", json={"owner": accepted["me"], "client_ids": [client_id]}).is_success
    now += 30
    assert not app.get(ROUTE).json().get("outbox")
    assert app.post(f"{ROUTE}/comments", json=body).is_success
    assert len(app.get(ROUTE).json()["threads"]) == 1


@pytest.mark.variant("real ids sent through the masking: distinct comments from one account must not share a key")
def test_shared_writes_with_distinct_client_ids_are_saved(app, lib):
    lib.calls.routes[f"GET {DESIGN}"] = lambda *_: (
        200, {**lib.view(), "features": ["comment_idempotency", "suggestion_idempotency"]})
    seen = set()

    def dedupe(save):
        def write(form, headers):
            identity = ("user_1", form["idempotency_key"])
            if identity in seen:
                return lib.answer()
            status, view = save(form, headers)
            if status == 200:
                seen.add(identity)
            return status, view
        return write

    lib.calls.routes[f"POST {DESIGN}/comments"] = dedupe(lib.comment)
    lib.calls.routes[f"POST {DESIGN}/suggestions"] = dedupe(lib.suggest)
    secret = "ghp_" + "a" * 36
    writes = [
        ("comments", {"anchor": SECTION, "text": "Check the workers."}),
        ("comments", {"anchor": SECTION, "text": f"Check the hosts. {secret}"}),
        ("suggestions", {"section": "summary", "start": 0, "before": "Workers", "after": "Hosts"}),
        ("suggestions", {"section": "summary", "start": 0, "before": "Workers", "after": f"Nodes {secret}"}),
    ]
    for tail, body in writes:
        client_id = str(uuid4())
        response = app.post(f"{ROUTE}/{tail}", json={**body, "client_id": client_id, "rev": 1})
        assert response.is_success
        receipt = response.json()["outbox"][-1]
        assert (receipt["client_id"], receipt["state"]) == (client_id, "sent")

    assert [(t["author"], t["kind"], t.get("after", t["text"])) for t in lib.threads] == [
        ("user_1", "comment", "Check the workers."),
        ("user_1", "comment", f"Check the hosts. {REDACTED}"),
        ("user_1", "suggestion", "Hosts"),
        ("user_1", "suggestion", f"Nodes {REDACTED}"),
    ]


def test_non_uuid_client_id_stays_out_of_library_write(app, lib):
    lib.calls.routes[f"GET {DESIGN}"] = lambda *_: (200, {**lib.view(), "features": ["comment_idempotency"]})
    client_id = f"{uuid4()}-{'a' * 36}"
    body = {"client_id": client_id, "rev": 1, "anchor": SECTION, "text": "Check the worker count."}
    receipt, = app.post(f"{ROUTE}/comments", json=body).json()["outbox"]
    assert receipt["state"] == "refused" and receipt["body"]["text"] == body["text"]
    assert f"POST {DESIGN}/comments" not in lib.calls.paths()


@pytest.mark.parametrize("attempted", [pytest.param(False, marks=pytest.mark.variant("a refused vote never sent must not block the sign-off queued after it")), True])
def test_refused_vote_leaves_following_signoff_deliverable(app, lib, db, attempted, delivery_jobs):
    route = f"POST {DESIGN}/votes"

    def offline(fields, headers):
        raise TransportError("offline", network="offline")

    lib.calls.routes[route] = offline
    if not attempted:
        read = lib.calls.routes[f"GET {DESIGN}"]
        lib.calls.routes[f"GET {DESIGN}"] = offline
        assert app.post(f"{ROUTE}/comments", json={"client_id": "comment", "rev": 1, "anchor": SECTION,
                                                  "text": "Check this"}).is_success
    assert app.post(f"{ROUTE}/votes", json={"client_id": "pick", "rev": 1,
                                            "decision": "d1", "option": "a"}).is_success
    assert app.post(f"{ROUTE}/sign-offs", json={"client_id": "sign", "rev": 1}).is_success
    assert not lib.sign_offs
    if not attempted:
        lib.calls.routes[f"GET {DESIGN}"] = read
    lib.calls.routes[route] = [(409, {"error": "stale"})]
    shared_docs.sync_open(db)
    delivered = app.get(ROUTE).json()
    assert delivered["signed_off"]
    state = next(item for item in delivered["outbox"] if item["client_id"] == "pick")["state"]
    assert state == ("unconfirmed" if attempted else "refused")
    if attempted:
        job, = delivery_jobs
        delivery_jobs.clear()
        job()
        reads = lib.calls.paths().count(f"GET {DESIGN}")
        lib.votes["d1"] = {"a": ["user_1"]}
        shared_docs.sync_open(db)
        assert lib.calls.paths().count(f"GET {DESIGN}") == reads
        # Get current evidence rather than polling the Library solely for a receipt.
        assert app.get(ROUTE).is_success
        delivery_jobs.pop()()
        assert lib.calls.paths().count(f"GET {DESIGN}") == reads + 1
        confirmed = app.get(ROUTE).json()
        assert next(item for item in confirmed["outbox"] if item["client_id"] == "pick")["state"] == "sent"


def test_signoff_confirmed_from_history_after_plan_advances(app, lib, db):
    route = f"POST {DESIGN}/sign-offs"
    save = lib.calls.routes[route]

    def lose_response(form, headers):
        save(form, headers)
        raise TransportError("connection lost", network="offline")

    lib.calls.routes[route] = lose_response
    assert app.post(f"{ROUTE}/sign-offs", json={"rev": 1, "client_id": "signed"}).is_success
    lib.rev = 2
    lib.calls.routes[route] = lambda *_: (409, {"error": "stale"})
    shared_docs.sync_open(db)
    receipt = app.get(ROUTE).json()["outbox"][0]
    assert receipt["state"] == "sent" and receipt["body"]["rev"] == 1


@pytest.mark.parametrize("tail,supported,view_only", [
    pytest.param("comments", False, True, marks=pytest.mark.variant("an older server without keys: a lost comment response is matched by content, not resent")),
    pytest.param("comments", True, True, marks=pytest.mark.variant("a view-only reader's keyed comment replay confirms without a write")),
    pytest.param("comments", True, False, marks=pytest.mark.variant(
        "With write access a keyed replay must confirm the original client ID without creating another comment.")),
    pytest.param("suggestions", False, True, marks=pytest.mark.variant("Legacy suggestions match the edit range and replacement.")),
    pytest.param("suggestions", True, True, marks=pytest.mark.variant("Suggestions require their own capability for keyed replay.")),
])
def test_lost_response_after_save(app, lib, supported, tail, view_only, db):
    client_id = str(uuid4())
    feature = "comment_idempotency" if tail == "comments" else "suggestion_idempotency"
    lib.calls.routes[f"GET {DESIGN}"] = lambda *_: (200, {**lib.view(), "features": [feature] if supported else []})
    route = f"POST {DESIGN}/{tail}"
    save = lib.calls.routes[route]
    keys = set()
    lose_response = True

    def library_write(form, headers):
        nonlocal lose_response
        key = form.get("idempotency_key")
        if not supported and key is not None:
            return 422, {"error": "unknown_field"}
        if key and key in keys:
            return lib.answer()
        answer = save(form, headers)
        keys.add(key)
        if lose_response:
            lose_response = False
            raise TransportError("connection lost", network="offline")
        return answer

    lib.calls.routes[route] = library_write
    content = {"anchor": SECTION} if tail == "comments" else {
        "section": "summary", "start": 0, "before": "Workers", "after": "Hosts"}
    sensitive = "ghp_" + "a" * 36
    body = {"rev": 1, "text": sensitive, **content}
    if tail == "suggestions":
        body["after"] = sensitive
    # An identical earlier change must not suppress the new one.
    save(mask_data(body), {})
    waiting = app.post(f"{ROUTE}/{tail}", json={**body, "client_id": client_id}).json()
    assert waiting["outbox"][0]["state"] == "waiting"
    read = lib.calls.routes[f"GET {DESIGN}"]
    lib.calls.routes[f"GET {DESIGN}"] = lambda *_: (403, {"error": "forbidden"})
    shared_docs.sync_open(db)
    denied = app.get(ROUTE)
    assert denied.status_code == 403
    details = denied.json()["error"]
    assert not details.get("refused_changes")
    assert details["unconfirmed_changes"] == [{"client_id": client_id, "tail": f"/{tail}", "rev": 1}]
    lib.calls.routes[f"GET {DESIGN}"] = read
    if view_only:
        lib.calls.routes[route] = lambda *_: (403, {"error": "forbidden"})
    else:
        # The acknowledgement is for the key; the newest identical comment is from elsewhere.
        save(mask_data(body), {})
    shared_docs.sync_open(db)
    sent = app.get(ROUTE).json()
    assert len(sent["threads"]) == (2 if view_only else 3)
    assert sent["outbox"][0]["state"] == ("unconfirmed" if supported and view_only else "sent")
    if not view_only:
        assert "thread_item" not in sent["outbox"][0]["body"]
    assert keys == ({client_id} if supported else {None})


@pytest.mark.parametrize("saved", [
    pytest.param(False, marks=pytest.mark.variant("a waiting write dropped under the redacted key still reaches the Library")),
    pytest.param(True, marks=pytest.mark.variant("a waiting write saved under the redacted key can appear twice")),
])
def test_waiting_comment_attempted_with_redacted_key(app, lib, db, saved):
    lib.calls.routes[f"GET {DESIGN}"] = lambda *_: (200, {**lib.view(), "features": ["comment_idempotency"]})
    route = f"POST {DESIGN}/comments"
    client_id = str(uuid4())
    body = {"rev": 1, "anchor": SECTION, "text": "Check the worker count."}
    keys = set() if saved else {REDACTED}

    def dedupe(form, headers):
        key = form["idempotency_key"]
        if key in keys:
            return lib.answer()
        status, view = lib.comment(form, headers)
        if status == 200:
            keys.add(key)
        return status, view

    def lost_redacted_response(form, headers):
        dedupe({**form, "idempotency_key": REDACTED}, headers)
        raise TransportError("connection lost", network="offline")

    lib.calls.routes[route] = lost_redacted_response
    waiting = app.post(f"{ROUTE}/comments", json={**body, "client_id": client_id}).json()
    assert waiting["outbox"][0]["state"] == "waiting"
    assert len(lib.threads) == int(saved)

    lib.calls.routes[route] = dedupe
    shared_docs.sync_open(db)
    view = app.get(ROUTE).json()
    assert view["outbox"][0]["state"] == "sent"
    assert [t["text"] for t in lib.threads] == [body["text"]] * (1 + saved)


@pytest.mark.parametrize("keyed", [pytest.param(True, marks=pytest.mark.variant("a keyed server keeps two identical comments with different client ids apart")), pytest.param(False, marks=pytest.mark.variant("without keys, an identical comment from another client id is still sent"))])
def test_identical_comment_with_another_client_id(app, lib, db, keyed):
    lib.calls.routes[f"GET {DESIGN}"] = lambda *_: (200, {**lib.view(), "features": ["comment_idempotency"] if keyed else []})
    route = f"POST {DESIGN}/comments"
    save = lib.calls.routes[route]
    lib.calls.routes[route] = [TransportError("offline", network="offline"), (403, {"error": "forbidden"})]
    body = {"rev": 1, "anchor": SECTION, "text": "Same comment"}
    first, second = str(uuid4()), str(uuid4())
    assert app.post(f"{ROUTE}/comments", json={**body, "client_id": first}).is_success
    shared_docs.sync_open(db)
    assert app.get(ROUTE).json()["outbox"][0]["state"] == "unconfirmed"
    lib.calls.routes[route] = save
    assert app.post(f"{ROUTE}/comments", json={**body, "client_id": second}).is_success
    view = app.get(ROUTE).json()
    receipts = {item["client_id"]: item for item in view["outbox"]}
    assert len(view["threads"]) == 1
    assert receipts[second]["body"]["thread_item"] == view["threads"][0]["id"]
    assert receipts[first]["state"] == "unconfirmed"
    if keyed:
        # Another device has no local receipt to exclude. Its words still cannot confirm this key.
        save(body, {})
        shared_docs.sync_open(db)
        assert app.get(ROUTE).json()["outbox"][0]["state"] == "unconfirmed"


@pytest.mark.variant("a reader whose access was revoked still sees their own receipt, without the document")
def test_revoked_reader_gets_own_receipt_without_document(app, lib):
    # This earlier comment can't read its anchor, so neither write reaches a POST.
    lib.calls.routes[f"GET {DESIGN}"] = [TransportError("offline", network="offline") for _ in range(2)]
    assert app.post(f"{ROUTE}/comments", json={"client_id": "comment", "rev": 1, "anchor": SECTION,
                                              "text": "Check this"}).is_success
    body = {"client_id": "vote", "rev": 1, "decision": "d1", "option": "b"}
    assert app.post(f"{ROUTE}/votes", json=body).is_success
    lib.calls.routes[f"GET {DESIGN}"] = lambda *_: (403, {"error": "forbidden"})
    response = app.get(ROUTE)
    assert response.status_code == 403 and "threads" not in response.json()
    assert [r["client_id"] for r in response.json()["error"]["refused_changes"]] == ["comment", "vote"]


def test_firewall_refusal_of_a_suggestion_is_kept_refused(app, lib, db):
    """The firewall in front of the Library refuses a body holding markup with its own
    403 page (no Library code): a refusal of its content, not of the reader's access,
    and never saved, so it isn't sent again and its text stays in the outbox."""
    route = f"POST {DESIGN}/suggestions"
    lib.calls.routes[route] = lambda *_: (403, {"text": "<html>403 Forbidden</html>", "content_type": "text/html"})
    body = {"client_id": "mockup", "rev": 1, "section": "summary", "start": 0, "before": "Workers",
            "after": "<svg><rect/></svg>"}
    item, = app.post(f"{ROUTE}/suggestions", json=body).json()["outbox"]
    assert (item["state"], item["code"]) == ("refused", "firewall")
    shared_docs.sync_open(db)
    assert lib.calls.paths().count(route) == 1
    kept, = app.get(ROUTE).json()["outbox"]
    assert (kept["state"], kept["body"]["after"]) == ("refused", body["after"])


def _offline(*_):
    raise TransportError("offline", network="offline")


@pytest.mark.variant("UC-03's journey case: a send survives a daemon restart and is resent once with its key, and a "
                     "double click is one message; later cards' tests reach the same lines piecemeal")
def test_f3_a_chat_send_goes_through_the_plan_outbox(db):
    doc, item = "org_a/c_general", ("k1", "/messages", {"text": "hello"})
    rows = plan_outbox.deliver_chat(db, "usr_me", doc, _offline, item=item)["rows"]
    assert [(r["client_id"], r["state"]) for r in rows] == [("k1", "waiting")]

    # The daemon restarted before the server answered: the row is sent once, with its key.
    sent = []
    again = type(db)(db.path)
    result = plan_outbox.deliver_chat(again, "usr_me", doc, lambda tail, body: sent.append((tail, body)) or {"id": "m1"})
    assert result == {"rows": [], "busy": None}
    assert sent == [("/messages", {"text": "hello", "idempotency_key": "k1"})]
    row = again.conn.execute("SELECT state, payload FROM plan_outbox WHERE client_id='k1'").fetchone()
    assert (row["state"], row["payload"]) == ("sent", '{"text": "hello"}')

    # The same key written again (a double click) is not a second message.
    plan_outbox.deliver_chat(again, "usr_me", doc, lambda tail, body: sent.append((tail, body)), item=item)
    assert len(sent) == 1


def test_a_row_no_one_can_name_the_failure_of_is_warned_about_without_its_text(db, caplog):
    def unknown(tail, body):
        raise ValueError(f"cannot encode {body['text']!r}")

    with pytest.raises(ValueError):
        plan_outbox.deliver_chat(db, "usr_me", "org_a/c_general", unknown, item=("k1", "/messages", {"text": "private words"}))
    warned = [r for r in caplog.records if r.levelname == "WARNING" and r.name == plan_outbox.log.name]
    assert len(warned) == 1 and "private words" not in warned[0].getMessage() and not warned[0].exc_info


@pytest.mark.variant("a waiting chat row beside a plan row: drain_pending without its kind filter hands the chat doc over")
def test_f3_the_plan_sync_pass_leaves_chat_rows_alone(db, monkeypatch):
    db.conn.execute("INSERT INTO plan_outbox(owner, doc, client_id, tail, payload) "
                    "VALUES('usr_me', 'doc_plan', 'p1', '/comments', '{}')")
    plan_outbox.deliver_chat(db, "usr_me", "org_a/c_general", _offline, item=("k1", "/messages", {"text": "hi"}))
    before = db.conn.execute("SELECT * FROM plan_outbox WHERE kind='chat'").fetchone()
    handed = []
    monkeypatch.setattr(shared_reader, "_deliver", lambda _db, owner, doc, *_a, **_k: handed.append(doc))

    shared_reader.drain_pending(db, "usr_me", None, None)

    assert handed == ["doc_plan"]
    assert dict(db.conn.execute("SELECT * FROM plan_outbox WHERE kind='chat'").fetchone()) == dict(before)


def test_legacy_bad_message_sequences_are_refused_without_blocking_delivery(db):
    from brindle.pro.chat_link import ChatApi

    sent = []

    class Api(ChatApi):
        def _call(self, method, path, body=None):
            sent.append(body["idempotency_key"])
            return {"seq": 1}       # the server's answer to a message it took: only that counts as sent

    api = Api("org_a")
    doc = "org_a/c_general"
    for item in [("edit", "/messages/-1", {"text": "edited"}), ("delete", "/messages/0", {"delete": True}),
                 ("next", "/messages", {"text": "hello"})]:
        plan_outbox.queue_chat(db, "usr_me", doc, item)
    result = plan_outbox.deliver_chat(db, "usr_me", doc, lambda tail, body: api.outbox_send("c_general", tail, body))
    assert sent == ["next"]
    assert [(r["client_id"], r["state"]) for r in result["rows"]] == [("edit", "refused"), ("delete", "refused")]


@pytest.mark.variant("Withdrawing access during the first send must stop the queued log upload but allow its deletion")
def test_withdrawn_batch_skips_refused_rows_but_still_deletes_the_log(db):
    doc = "org_a/s/root1"
    for key, tail in [("status", "/status"), ("log", "/log"), ("delete", "/log/delete")]:
        plan_outbox.queue_chat(db, "usr_me", doc, (key, tail, {"text": key}), kind="session")
    sent = []

    def send(tail, body):
        assert not db.conn.in_transaction
        sent.append(tail)
        if tail == "/status":
            plan_outbox.refuse_chat(db.conn, doc)
        return {}

    rows = plan_outbox.deliver_chat(db, "usr_me", doc, send)["rows"]
    assert sent == ["/status", "/log/delete"]
    assert [(r["client_id"], r["state"]) for r in rows] == [("status", "refused"), ("log", "refused")]


def test_chat_reliability_unnamed_gateway_errors_preserve_stream_order_with_a_limit(db, monkeypatch):
    now = [100.0]
    monkeypatch.setattr(plan_outbox, "time", SimpleNamespace(time=lambda: now[0]))
    doc, other = "org_a/c_general", "org_a/c_other"
    plan_outbox.queue_chat(db, "usr_me", doc, ("k1", "/messages", {"text": "first"}))
    plan_outbox.queue_chat(db, "usr_me", doc, ("k2", "/messages", {"text": "second"}))
    plan_outbox.queue_chat(db, "usr_me", doc, ("s1", "/log", {"text": "log"}), kind="session")
    plan_outbox.queue_chat(db, "usr_me", doc, ("s2", "/status", {"text": "status"}), kind="session")
    plan_outbox.queue_chat(db, "usr_me", doc, ("thread", "/messages", {"text": "reply", "root": 1}))
    plan_outbox.queue_chat(db, "usr_me", other, ("other", "/messages", {"text": "other"}))
    errors = {"k1": (403, None), "s1": (404, None), "s2": (403, "not_a_member")}
    sent = []

    def send(tail, body):
        key = body["idempotency_key"]
        if key in errors:
            status, code = errors[key]
            raise analysis_docs.Refused("gateway", status, code)
        sent.append(key)
        return {}

    rows = plan_outbox.deliver_chat(db, "usr_me", doc, send)["rows"]
    assert [(r["client_id"], r["state"], r["code"]) for r in rows] == [
        ("k1", "waiting", None), ("k2", "waiting", None), ("s1", "waiting", None),
        ("s2", "refused", "not_a_member")]
    assert sent == ["thread"]
    assert plan_outbox.deliver_chat(db, "usr_me", other, send)["rows"] == []
    assert sent == ["thread", "other"]

    count, = db.conn.execute("SELECT attempted FROM plan_outbox WHERE client_id='k1'").fetchone()
    assert count == 1
    now[0] += 86400
    restarted = type(db)(db.path)
    plan_outbox.deliver_chat(restarted, "usr_me", doc, send)
    count, = restarted.conn.execute("SELECT attempted FROM plan_outbox WHERE client_id='k1'").fetchone()
    assert count == 2
    errors["k1"] = (429, "chat_busy")
    plan_outbox.deliver_chat(restarted, "usr_me", doc, send)
    count, = restarted.conn.execute("SELECT attempted FROM plan_outbox WHERE client_id='k1'").fetchone()
    assert count == 0
    assert sent == ["thread", "other"]

    errors["k1"] = (403, None)
    plan_outbox.deliver_chat(restarted, "usr_me", doc, send)
    for _ in range(58):
        plan_outbox.deliver_chat(restarted, "usr_me", doc, send)
    count, = restarted.conn.execute("SELECT attempted FROM plan_outbox WHERE client_id='k1'").fetchone()
    assert count == 59
    assert sent == ["thread", "other"]

    rows = plan_outbox.deliver_chat(restarted, "usr_me", doc, send)["rows"]
    assert sent == ["thread", "other", "k2"]
    assert [(r["client_id"], r["state"], r["code"]) for r in rows] == [
        ("k1", "refused", "unconfirmed"), ("s1", "waiting", None),
        ("s2", "refused", "not_a_member")]


@pytest.mark.parametrize("bytes_kept", [
    True, pytest.param(False, marks=pytest.mark.variant("a refused file whose copy is gone must keep its message refused"))])
def test_file_resend_retries_the_refused_file_before_its_message(db, tmp_path, bytes_kept):
    doc, copy = "org_a/c_general", tmp_path / "f1-note.txt"
    copy.write_bytes(b"hello")
    plan_outbox.queue_chat(db, "usr_me", doc, ("f1", "/files", {"name": "note.txt", "path": str(copy)}), kind="file")
    plan_outbox.queue_chat(db, "usr_me", doc, ("m1", "/messages", {"text": "see", "files": ["f1"]}))
    forbidden = analysis_docs.Refused("no", 403, "forbidden")
    sent = []

    def send(tail, body):
        if tail == "/files" and not sent:
            sent.append("denied")
            raise forbidden
        sent.append(tail)
        return {"id": "srv1"} if tail == "/files" else {}

    rows = plan_outbox.deliver_chat(db, "usr_me", doc, send)["rows"]
    assert [(r["client_id"], r["state"], r["code"]) for r in rows] == [
        ("f1", "refused", "forbidden"), ("m1", "refused", "file_refused")]

    # Permissions are restored; the person sends the message again.
    if not bytes_kept:
        copy.unlink()
    outcome = plan_outbox.resend_chat(db, "usr_me", doc, "m1")
    rows = plan_outbox.deliver_chat(db, "usr_me", doc, send)["rows"]
    if bytes_kept:
        assert outcome == "moved" and sent == ["denied", "/files", "/messages"]
        assert rows == []
    else:
        assert outcome == "missing" and plan_outbox.missing_files(db, "usr_me", doc, "m1") == ["f1"]
        assert [(r["client_id"], r["state"]) for r in rows] == [("f1", "refused"), ("m1", "refused")]


@pytest.mark.variant("Discard between the last file lookup and resend must leave no orphaned uploads")
def test_file_resend_does_not_requeue_files_of_a_message_discarded_meanwhile(db, tmp_path, monkeypatch):
    doc, copy = "org_a/c_general", tmp_path / "f1-note.txt"
    copy.write_bytes(b"hello")
    plan_outbox.queue_chat(db, "usr_me", doc, ("f1", "/files", {"name": "note.txt", "path": str(copy)}), kind="file")
    plan_outbox.queue_chat(db, "usr_me", doc, ("m1", "/messages", {"text": "see", "files": ["f1"]}))
    db.conn.execute("UPDATE plan_outbox SET state='refused', code='forbidden' WHERE kind!='plan'")
    real, reads, discarded = plan_outbox._refused_files, [], []

    def refused_files_then_discard(*args):
        # The person's Discard lands after resend captured the files to move (the last read), before it writes.
        found = real(*args)
        reads.append(found)
        if len(reads) == 2:
            discarded.append(plan_outbox.discard_chat(db, "usr_me", doc, "m1"))
        return found

    monkeypatch.setattr(plan_outbox, "_refused_files", refused_files_then_discard)
    outcome = plan_outbox.resend_chat(db, "usr_me", doc, "m1")
    monkeypatch.undo()

    assert discarded == [True] and reads[-1] == [("f1", str(copy))]
    assert [(r["client_id"], r["state"]) for r in plan_outbox.chat_rows(db, "usr_me", doc)] == [("f1", "refused")]
    assert outcome == "none"


def test_retention_sweeps_abandoned_staged_files_and_keeps_referenced_ones(db, tmp_path):
    from brindle import chat_cache

    doc, now, day = "org_a/c_general", 2_000_000_000.0, chat_cache.DAY
    copies = {}
    for key, age in [("partial", 10), ("discarded", 10), ("refused", 10), ("flight", 10), ("fresh", 1)]:
        copies[key] = tmp_path / f"{key}-note.txt"
        copies[key].write_bytes(b"hello")
        os.utime(copies[key], (now - age * day, now - age * day))    # the fake clock: staged ``age`` days ago
        plan_outbox.queue_chat(db, "usr_me", doc, (key, "/files", {"name": "note.txt", "path": str(copies[key])}),
                               kind="file")
    # "partial": staged, and the person never sent the message. "discarded": its refused message was discarded.
    plan_outbox.queue_chat(db, "usr_me", doc, ("m_gone", "/messages", {"text": "x", "files": ["discarded"]}))
    plan_outbox.queue_chat(db, "usr_me", doc, ("m_refused", "/messages", {"text": "x", "files": ["refused"]}))
    plan_outbox.queue_chat(db, "usr_me", doc, ("m_flight", "/messages", {"text": "x", "files": ["flight"]}))
    db.conn.execute("UPDATE plan_outbox SET state='refused', code='forbidden' "
                    "WHERE client_id IN ('discarded','m_gone','refused','m_refused')")
    assert plan_outbox.discard_chat(db, "usr_me", doc, "m_gone")

    chat_cache.apply_retention(db, "org_a", 7, now)

    kept = [r["client_id"] for r in plan_outbox.chat_rows(db, "usr_me", doc) if r["kind"] == "file"]
    assert kept == ["refused", "flight", "fresh"]
    assert sorted(k for k, path in copies.items() if path.exists()) == ["flight", "fresh", "refused"]


@pytest.mark.variant("the prune is one SQL statement other retention tests run with no sent rows: only this test "
                     "checks which delivered receipts it drops and which it must keep")
def test_sent_retention_drops_obsolete_receipts_and_keeps_what_is_read_again(db):
    from brindle import chat_cache

    now, chat, session = 2_000_000_000.0, "org_a/c_general", "org_a/s/root1"
    old, fresh = now - 2 * chat_cache.DAY, now - 3600       # the fake clock: when each row was delivered
    rows = [  # (doc, key, kind, tail, state, payload, launch, sent_at)
        (session, "status", "session", "/status", "sent", {}, None, old),
        (session, "log", "session", "/log", "sent", {}, None, old),
        (session, "delete", "session", "/log/delete", "sent", {}, None, old),          # the delete's confirmation
        (chat, "plain", "chat", "/messages", "sent", {}, None, old),
        (chat, "unfollow", "chat", "/prefs", "sent", {}, None, old),
        (chat, "recent", "chat", "/messages", "sent", {}, None, fresh),                # a double click may follow
        (chat, "noticed", "chat", "/messages", "sent", {"notices": [{"sub": "usr_x"}]}, None, old),
        (chat, "display", "chat", "/messages", "sent", {"text": "hello", "root": 1}, None, now - 180),
        (chat, "display_notice", "chat", "/messages", "sent",
         {"text": "hello", "root": 1, "notices": [{"sub": "usr_y"}]}, None, now - 180),
        (chat, "muted", "chat", "/prefs", "sent", {"mute_changed": True}, None, old),
        ("org_a/library", "dec1", "decision", "/library", "sent", {}, None, old),      # its key is the decision's
        (chat, "act-accept-r1", "request", "/requests/r1/act", "sent", {"launch_recorded": True},
         {"request": "r1"}, old),
        (chat, "f_named", "file", "/files", "sent", {"id": "srv1"}, None, old),
        (chat, "f_done", "file", "/files", "sent", {"id": "srv2"}, None, old),
        (chat, "m_refused", "chat", "/messages", "refused", {"text": "x", "files": ["f_named"]}, None, None),
        (chat, "m_sent", "chat", "/messages", "sent", {}, None, old),
        (chat, "waiting", "chat", "/messages", "waiting", {"text": "later"}, None, None),
    ]
    for where, key, kind, tail, state, payload, launch, sent_at in rows:
        db.conn.execute("INSERT INTO plan_outbox(owner,doc,client_id,tail,payload,kind,state,launch,sent_at) "
                        "VALUES('usr_me',?,?,?,?,?,?,?,?)", (where, key, tail, json.dumps(payload), kind, state,
                                                            json.dumps(launch) if launch else None, sent_at))

    chat_cache.apply_retention(db, "org_a", None, now)      # no retention policy: receipts are still bounded

    kept = {r["client_id"] for r in db.conn.execute("SELECT client_id FROM plan_outbox")}
    assert kept == {"delete", "recent", "noticed", "display", "display_notice", "muted", "dec1",
                    "act-accept-r1", "f_named", "m_refused", "waiting"}
    payloads = {r["client_id"]: json.loads(r["payload"]) for r in db.conn.execute(
        "SELECT client_id,payload FROM plan_outbox WHERE client_id IN ('display','display_notice')")}
    assert payloads == {"display": {}, "display_notice": {"notices": [{"sub": "usr_y"}]}}


@pytest.mark.variant("which index a query uses is invisible to line coverage: only the pass's SQLite step count "
                     "shows it walking the kept receipts")
def test_sent_retention_kept_receipts_do_not_slow_a_delivery_pass(db):
    doc, history = "org_a/c_general", iter(range(10**6))

    def keep_receipts(n):       # receipts retention must keep (a notice each) pile up beside the pending work
        with db.tx() as conn:    # one commit per batch, not one per row
            conn.executemany("INSERT INTO plan_outbox(owner,doc,client_id,tail,payload,kind,state,sent_at) "
                             "VALUES('usr_me',?,?,'/messages','{\"notices\":[{\"sub\":\"usr_x\"}]}','chat','sent',1)",
                             [(doc, f"old{next(history)}") for _ in range(n)])

    def steps_of_a_pass():
        counted = [0]
        db.conn.set_progress_handler(lambda: counted.__setitem__(0, counted[0] + 1), 10)
        try:
            docs = plan_outbox.chat_docs_waiting(db, "usr_me", "org_a/")
            rows = plan_outbox.deliver_chat(db, "usr_me", doc, _offline)["rows"]
            launches = plan_outbox.confirmed_launches(db, "usr_me", doc)
        finally:
            db.conn.set_progress_handler(None, 0)
        assert (docs, [r["client_id"] for r in rows], launches) == ([doc], ["waiting"], ["r1"])
        return counted[0]

    plan_outbox.queue_chat(db, "usr_me", doc, ("waiting", "/messages", {"text": "later"}))
    plan_outbox.queue_chat(db, "usr_me", doc, ("act-accept-r1", "/requests/r1/act", {}), kind="request",
                           launch={"request": "r1"})
    db.conn.execute("UPDATE plan_outbox SET state='sent', sent_at=1 WHERE client_id='act-accept-r1'")
    keep_receipts(20)
    few = steps_of_a_pass()
    keep_receipts(3000)
    assert steps_of_a_pass() <= few * 2


@pytest.mark.parametrize("failing", [
    "stat", pytest.param("unlink", marks=pytest.mark.variant("a failed unlink must keep the row tracking its copy"))])
def test_abandoned_staged_file_survives_a_filesystem_error_until_retention_can_remove_it(db, tmp_path, monkeypatch,
                                                                                       failing):
    from brindle import chat_cache

    doc, now = "org_a/c_general", 2_000_000_000.0
    copy = tmp_path / "f1-note.txt"
    copy.write_bytes(b"hello")
    os.utime(copy, (now - 10 * chat_cache.DAY, now - 10 * chat_cache.DAY))
    plan_outbox.queue_chat(db, "usr_me", doc, ("f1", "/files", {"name": "note.txt", "path": str(copy)}), kind="file")
    real = getattr(os, failing)

    def denied(path, *args, **kwargs):
        if str(path) == str(copy):
            raise PermissionError(13, "denied", str(path))
        return real(path, *args, **kwargs)

    monkeypatch.setattr(os, failing, denied)
    chat_cache.apply_retention(db, "org_a", 7, now)
    monkeypatch.undo()
    assert [r["client_id"] for r in plan_outbox.chat_rows(db, "usr_me", doc)] == ["f1"] and copy.exists()

    # Access is back: the next sweep removes both.
    chat_cache.apply_retention(db, "org_a", 7, now)
    assert plan_outbox.chat_rows(db, "usr_me", doc) == [] and not copy.exists()
