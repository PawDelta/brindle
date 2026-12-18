"""Delivering messages through Claude Code's own inbox.

Every Claude Code session listens on a Unix socket for messages from other
sessions, and tells its child processes where it is (``CLAUDE_CODE_MESSAGING_SOCKET``
and ``CLAUDE_CODE_MESSAGING_TOKEN``). brindle's hooks are such children, so the
SessionStart hook records the socket for the agent, and from then on brindle
sends messages to it there instead of typing them into the agent's pane.

What that changes: a message no longer waits for the agent to go idle. An
idle agent starts a new turn with it; a busy one gets it between tool calls
and acts on it once the current step is done. And nothing depends on
reading the screen to know when typing is safe.

The wire format (a JSON line each): an auth frame, then the message::

    {"type": "auth", "token": "<token>"}
    {"type": "user", "message": {"content": "<text>"}, "from": "brindle",
     "priority": "next", "uuid": "<uuid>"}

Claude Code presents the text as a message from a peer named ``from``. It
respects the session's ``crossSessionInbound`` setting: ``accept`` (the
default) delivers, ``hold`` asks the person first, ``refuse`` drops. Typing
into the pane remains the fallback whenever the socket isn't there.

An interactive chat (a supervisor) doesn't use it: Claude Code shows each
such message under a block of peer-session safety text, which fills the
person's chat. Its messages go through brindle's own waiter hook instead
(brindle.wake).
"""

from __future__ import annotations

import json
import os
import socket
import uuid
from collections.abc import Callable

from brindle.db import DB, Agent

SOCKET_VAR = "CLAUDE_CODE_MESSAGING_SOCKET"
TOKEN_VAR = "CLAUDE_CODE_MESSAGING_TOKEN"
SEND_TIMEOUT = 3.0


def without_launcher_inbox(argv: list[str]) -> list[str]:
    """``argv``, run without the inbox variables of whoever launches it. An
    agent started from inside a Claude Code session (its Bash tool, or brindle's
    MCP server) would otherwise inherit that session's inbox, and its hooks
    would record the launcher's socket as its own. Claude Code sets its own
    for its children."""
    return ["env", "-u", SOCKET_VAR, "-u", TOKEN_VAR, *argv]


def drop_foreign(db: DB) -> int:
    """Forget an inbox recorded for an agent that isn't Claude Code (an older
    brindle recorded its launcher's). Returns how many were dropped."""
    dropped = 0
    for a in db.list_agents():
        if a.provider != "claude" and (a.inbox_socket or a.inbox_token):
            db.update_agent(a.id, inbox_socket=None, inbox_token=None)
            dropped += 1
    return dropped


def record_from_environment(db: DB, agent_id: str) -> bool:
    """Called from a hook running inside the agent's Claude Code process:
    remember its inbox. Returns whether one was found."""
    path, token = os.environ.get(SOCKET_VAR), os.environ.get(TOKEN_VAR)
    if not path or not token:
        return False
    db.update_agent(agent_id, inbox_socket=path, inbox_token=token)
    return True


def usable(agent: Agent) -> bool:
    # Only a Claude Code session has an inbox. A socket recorded for any
    # other CLI is its launcher's (an older brindle recorded it), and a message
    # sent there would land in the supervisor's chat instead of the agent's pane.
    # Windows' Python has no Unix sockets: the pane is used there.
    return (hasattr(socket, "AF_UNIX") and agent.provider == "claude" and bool(agent.inbox_socket) and bool(agent.inbox_token)
            and os.path.exists(agent.inbox_socket))


def send(agent: Agent, text: str, sender: str = "brindle", timeout: float = SEND_TIMEOUT, *,
         authorize: Callable[[], bool] | None = None) -> bool:
    """Deliver ``text`` to the agent's inbox. False if it couldn't be."""
    from brindle import identity_lock

    if not usable(agent):
        return False
    frames = [
        {"type": "auth", "token": agent.inbox_token},
        {"type": "user", "message": {"content": text}, "from": sender,
         "priority": "next", "uuid": str(uuid.uuid4())},
    ]
    payload = "".join(json.dumps(f) + "\n" for f in frames).encode()
    try:
        s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            s.settimeout(timeout)
            s.connect(agent.inbox_socket)
            # Connection can block across an identity change. No content,
            # including the auth frame, leaves until this final check passes.
            if authorize is not None and not authorize():
                return False
            identity_lock.ensure(agent)
            s.sendall(payload)
        finally:
            s.close()
    except OSError:
        return False
    return True
