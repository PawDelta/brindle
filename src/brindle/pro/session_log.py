"""Supervisor sessions in Team chat: status, log and the permission events
(docs/design/team-chat/spec.md, sections 5.11 and 5.13). Card s2 builds the uploader; card a3 adds
the request and preset fields of the status body and the preset check, in a function of its own.
"""

from __future__ import annotations

import json
from typing import Any

from brindle.chat_stub import NotBuilt
from brindle.db import DB

RENEW_SECONDS = 60          # a running session's status is renewed this often (section 5.11)


def offered(db: DB, root_id: str) -> bool:
    """Whether a session is offered to the team: not private, a repository with an address, linked to
    a channel the person is in. Anything it cannot tell is "not offered"."""
    raise NotBuilt("s2", "session_log.offered")


def state_of(db: DB, root_id: str) -> str:
    """brindle's own state as the server's: ``working``, ``waiting_owner`` or ``idle``."""
    raise NotBuilt("s2", "session_log.state_of")


def status_body(db: DB, root_id: str, event: str) -> dict[str, Any]:
    raise NotBuilt("s2", "session_log.status_body")


def set_private(db: DB, root_id: str, private: bool) -> dict[str, Any]:
    raise NotBuilt("s2", "session_log.set_private")


def publish_permission(db: DB, root_id: str, hold: dict[str, Any]) -> None:
    """A ``permission_request`` event for a hold of an offered session (section 5.13, item 1)."""
    raise NotBuilt("s2", "session_log.publish_permission")


def publish_permission_state(db: DB, root_id: str, request_id: str, state: str) -> None:
    """``permission_state`` with the hold's id and ``answered`` or ``expired`` (section 5.13, item 2)."""
    raise NotBuilt("s2", "session_log.publish_permission_state")


def forget(db: DB, root_id: str) -> None:
    raise NotBuilt("s2", "session_log.forget")


class Uploader:
    """Follows each offered session: status on start, state, milestone and finish, a renewal every
    ``RENEW_SECONDS``, and a native session's masked log in batches through the outbox."""

    def __init__(self, db_factory: Any = DB) -> None:
        self._db_factory = db_factory

    def tick(self, now: float) -> None:
        raise NotBuilt("s2", "session_log.Uploader.tick")

    def upload_log(self, db: DB, root_id: str) -> int:
        raise NotBuilt("s2", "session_log.Uploader.upload_log")


# -- a3 ---------------------------------------------------------------------------------------------


# Which request a session works on: an agent mark on its root, until s2's chat_sessions row holds it
# (section 5.11 names the field ``request`` there). JSON {"request", "conv", "org", "preset"}.
REQUEST_MARK = "chat-request"
PRESET_MISSING = "its restricted preset is missing"


def record_request(db: DB, root_id: str, request: str, conv: str, org: str, preset: str | None) -> None:
    db.set_mark(root_id, REQUEST_MARK, json.dumps({"request": request, "conv": conv, "org": org, "preset": preset}))


def request_of(db: DB, root_id: str) -> dict[str, Any] | None:
    """The request session ``root_id`` works on ({"request", "conv", "org", "preset"}), or None."""
    raw = db.mark(root_id, REQUEST_MARK)
    try:
        got = json.loads(raw) if raw else None
    except ValueError:
        return None
    return got if isinstance(got, dict) and got.get("request") else None


def session_for_request(db: DB, request: str) -> str | None:
    """The session (root agent id) started for ``request`` on this machine, or None."""
    for row in db.marks_of_kind(REQUEST_MARK):
        try:
            if json.loads(row["value"]).get("request") == request:
                return str(row["agent_id"])
        except (ValueError, AttributeError):
            continue
    return None


def stop_without_preset(db: DB, root_id: str) -> bool:
    """A running session working on a request whose preset entry is missing from the permission store
    is stopped, ``fail`` is sent and its owner is told; nothing is written back (section 5.12). True
    when it stopped the session."""
    from brindle import agents, permissions

    made = request_of(db, root_id)
    root = db.get_agent(root_id)
    if not made or not made.get("preset") or root is None or root.status in ("paused", "done", "failed"):
        return False
    if permissions.session_preset(root_id) is not None:
        return False
    # The existing Stop (its work kept), then the root failed with the reason, which the Inbox shows.
    agents.pause(db, root_id)
    db.update_agent(root_id, failed_why=FAILED_PRESET)
    db.set_status(root_id, "failed")
    _send_fail(db, made, PRESET_MISSING)
    return True


FAILED_PRESET = "preset"      # Agent.failed_why: service.inbox.FAILED says it to the person


def _send_fail(db: DB, made: dict[str, Any], reason: str) -> None:
    """``fail`` for the request through the outbox (sent when the link next can)."""
    import uuid

    from brindle import plan_outbox
    from brindle.pro import chat_link

    link = chat_link.active()
    owner = (link.me or {}).get("sub") if link is not None else None
    if link is None or not owner or link.org != made.get("org"):
        return
    conv = str(made.get("conv") or "")
    plan_outbox.queue_chat(db, owner, f"{link.org}/{conv}",
                           (uuid.uuid4().hex, f"/requests/{made['request']}/act",
                            {"action": "fail", "expect": "working", "reason": reason}), kind="request")
    link.wake(conv)
