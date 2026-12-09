"""Supervisor sessions in Team chat: status, log and the permission events
(docs/design/team-chat/spec.md, sections 5.11 and 5.13). Card s2 builds the uploader; card a3 adds
the request and preset fields of the status body and the preset check, in a function of its own.
"""

from __future__ import annotations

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


def stop_without_preset(db: DB, root_id: str) -> bool:
    """A running session working on a request whose preset entry is missing from the permission store
    is stopped, ``fail`` is sent and its owner is told; nothing is written back (section 5.12). True
    when it stopped the session."""
    raise NotBuilt("a3", "session_log.stop_without_preset")
