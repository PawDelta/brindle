"""Supervisor sessions in Team chat: status, log and the permission events (card s2;
docs/design/team-chat/spec.md, sections 5.11 and 5.13)."""

from __future__ import annotations

import json

from brindle import chat_cache, plan_outbox, wake
from brindle.db import DB, Agent, Workspace
from brindle.pro import session_log
from brindle.pro.chat_link import ChatApi


CONV = "c" * 32


# The fields the server's status route takes; it refuses any other (StatusIn, extra="forbid").
STATUS_FIELDS = {"repo", "branch", "tag", "goal", "state", "milestone", "blocked_on", "plan", "conv", "request",
                 "preset", "event"}


class Server:
    """The two session routes as the server takes them: each body recorded as it arrives."""

    def __init__(self) -> None:
        self.got: list[tuple[str, dict]] = []
        self.head = 0

    def session_status(self, session: str, body: dict) -> dict:
        self.got.append(("status", body))
        return {"tag": body["tag"], "session_conv": "e" * 32}

    def log_append(self, session: str, body: dict) -> dict:
        self.got.append(("log", body))
        if body["first"] == self.head + 1:
            self.head += len(body["events"])
        return {"head": self.head}


def deliver(db: DB, server: Server) -> None:
    """What the chat link does with the session's waiting rows (ChatLink.deliver_session)."""
    plan_outbox.deliver_chat(db, "usr_me", session_log.doc("org_1", "root_1"),
                             lambda tail, body: session_log.send_row(db, server, "root_1", tail, body), kind="session")


def test_s2_permission_request_is_published_and_the_answer_path_is_reserved(tmp_path, monkeypatch):
    db = DB()
    chat_cache.save_bootstrap(db, "org_1", {"me": {"sub": "usr_me"}, "conversations": [
        {"conv": CONV, "type": "channel", "links": ["github.com/acme/search"]}]})
    ws = Workspace("ws", str(tmp_path), "search", "main", "main", None, str(tmp_path), None, "", 0)
    db.add_workspace(ws)
    db.add_agent(Agent("root_1", ws.id, "supervisor", "claude", None, "interactive", "idle", "", None, 0))
    monkeypatch.setattr(chat_cache, "repo_address", lambda repo_root: "github.com/acme/search")
    session_log.note_offered(db, "root_1", "org_1", CONV)     # the uploader found it offered in #search
    assert session_log.queue_status(db, "root_1", "start")
    hold = {"id": "req_1", "kind": "bash", "detail": "git push origin main", "waits_on": "usr_me"}
    session_log.publish_permission(db, "root_1", hold)
    session_log.publish_permission_state(db, "root_1", "req_1", "answered")
    queued = db.conn.execute("SELECT payload FROM plan_outbox WHERE kind = 'session' ORDER BY seq").fetchall()
    assert [row[0].count('"permission_') for row in queued] == [0, 1, 1]
    [request] = json.loads(queued[1][0])["events"]
    assert (request["id"], request["state"], request["waits_on"], request["masked"]) == ("req_1", "pending", "usr_me", 1)
    assert not any("allow" in row[0] for row in queued)                 # nothing about the answer itself
    assert not hasattr(ChatApi, "permission_answer")

    server = Server()
    deliver(db, server)
    assert [kind for kind, _ in server.got] == ["status", "log", "log"]
    assert set(server.got[0][1]) <= STATUS_FIELDS                       # the outbox's key stays off the status
    assert [body["first"] for _, body in server.got[1:]] == [1, 2]      # each batch after the server's head

    session_log.publish_permission(db, "root_1", {**hold, "id": "req_2"})   # still waiting when made private
    session_log.set_private(db, "root_1", True)                         # a private session publishes none of this
    session_log.publish_permission(db, "root_1", {**hold, "id": "req_3"})
    waiting = db.conn.execute("SELECT payload FROM plan_outbox WHERE kind = 'session' AND state = 'waiting'"
                              ).fetchall()
    assert [json.loads(row[0]).get("event") for row in waiting] == ["finish"]   # what still waited is dropped


def test_s2_a_remote_message_reaches_a_cli_lead_through_wake_frame():
    db = DB()
    framed = wake.frame(db, "Is the index rebuilt?", "remote:person:jon", "n0nce")
    first = framed.split("\n", 1)[0]
    assert "jon (remote" in first                       # named as a remote teammate, by its recorded sender
    assert "agent" not in first                         # never as one of this session's agents
