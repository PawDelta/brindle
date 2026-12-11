"""Supervisor sessions in Team chat: status, log and the permission events (card s2;
docs/design/team-chat/spec.md, sections 5.11 and 5.13)."""

from __future__ import annotations

import json

from brindle import chat_cache, wake
from brindle.db import DB
from brindle.pro import session_log
from brindle.pro.chat_link import ChatApi


CONV = "c" * 32


def test_s2_permission_request_is_published_and_the_answer_path_is_reserved():
    db = DB()
    chat_cache.save_bootstrap(db, "org_1", {"me": {"sub": "usr_me"}, "conversations": [
        {"conv": CONV, "type": "channel", "links": ["github.com/acme/search"]}]})
    session_log.note_offered(db, "root_1", "org_1", CONV)     # the uploader found it offered in #search
    hold = {"id": "req_1", "kind": "bash", "detail": "git push origin main", "waits_on": "usr_me"}
    session_log.publish_permission(db, "root_1", hold)
    session_log.publish_permission_state(db, "root_1", "req_1", "answered")
    queued = db.conn.execute("SELECT payload FROM plan_outbox WHERE kind = 'session' ORDER BY seq").fetchall()
    assert [row[0].count('"permission_') for row in queued] == [1, 1]
    [request] = json.loads(queued[0][0])["events"]
    assert (request["id"], request["state"], request["waits_on"], request["masked"]) == ("req_1", "pending", "usr_me", 1)
    assert not any("allow" in row[0] for row in queued)                 # nothing about the answer itself
    assert not hasattr(ChatApi, "permission_answer")

    session_log.set_private(db, "root_1", True)                         # a private session publishes none of this
    session_log.publish_permission(db, "root_1", {**hold, "id": "req_2"})
    assert db.conn.execute("SELECT COUNT(*) FROM plan_outbox WHERE kind = 'session' AND state = 'waiting'"
                           ).fetchone()[0] == 0                         # what still waited is dropped too


def test_s2_a_remote_message_reaches_a_cli_lead_through_wake_frame():
    db = DB()
    framed = wake.frame(db, "Is the index rebuilt?", "remote:person:jon", "n0nce")
    first = framed.split("\n", 1)[0]
    assert "jon (remote" in first                       # named as a remote teammate, by its recorded sender
    assert "agent" not in first                         # never as one of this session's agents
