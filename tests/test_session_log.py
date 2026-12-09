"""Supervisor sessions in Team chat: status, log and the permission events (card s2;
docs/design/team-chat/spec.md, sections 5.11 and 5.13)."""

from __future__ import annotations

import pytest

from brindle import wake
from brindle.db import DB
from brindle.pro import session_log
from brindle.pro.chat_link import ChatApi


@pytest.mark.team_chat("s2")
def test_s2_permission_request_is_published_and_the_answer_path_is_reserved():
    db = DB()
    hold = {"id": "req_1", "kind": "bash", "detail": "git push origin main", "waits_on": "usr_me"}
    session_log.publish_permission(db, "root_1", hold)
    session_log.publish_permission_state(db, "root_1", "req_1", "answered")
    queued = db.conn.execute("SELECT payload FROM plan_outbox WHERE kind = 'session' ORDER BY seq").fetchall()
    assert [row[0].count('"permission_') for row in queued] == [1, 1]
    assert not any("allow" in row[0] for row in queued)                 # nothing about the answer itself
    assert not hasattr(ChatApi, "permission_answer")


@pytest.mark.team_chat("s2")
def test_s2_a_remote_message_reaches_a_cli_lead_through_wake_frame():
    db = DB()
    framed = wake.frame(db, "Is the index rebuilt?", "remote:person:jon", "n0nce")
    first = framed.split("\n", 1)[0]
    assert "jon (remote" in first                       # named as a remote teammate, by its recorded sender
    assert "agent" not in first                         # never as one of this session's agents
