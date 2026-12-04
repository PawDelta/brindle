"""The native loop as a session's supervisor (design: docs/native-supervisor.md).

Stubs only: each part below is filled in by its own worker, against its
xfail test in tests/test_native_supervisor.py. The parts:

- tools (``SupervisorTools``): brindle's supervisor tools over an MCP client
  of ``brindle mcp``, so the loop gets the same list, schemas and refusals a
  CLI supervisor gets.
- delivery (``take_turn_input``): the next queued message, and whether the
  person wrote it (so autopilot hears them, as the prompt-submit hook does).
- turn end (``end_turn``): what the Stop hook does for a CLI supervisor:
  queued-task sweep, supervisor_state's refresh, autopilot's nudge.
- prompt (``system_prompt``): the supervisor's system prompt for the loop.
- permissions (``supervisor_permissions``): every brindle tool allowed, the
  rest by the profile's mode and allowed_tools, asks held for the app.
- launch (``supervisor_problem``, ``run_supervisor``): why a profile can't
  lead a session, and the runner that leads one.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from typing import Any

from brindle.db import DB
from brindle.native.permissions import Permissions
from brindle.native.tools import Tool
from brindle.profiles import Profile

# -- tools -------------------------------------------------------------------


class SupervisorTools:
    """brindle's supervisor tools for the native loop, through an MCP client.

    Default: a stdio session with ``brindle mcp``, started with
    ``providers.mcp_server_spec(agent_id)`` (so BRINDLE_AGENT_ID names this
    supervisor), on an event loop of its own thread, as the loop is
    synchronous. ``server``: an in-process MCPServer instead (tests). Used as
    a context manager; ``tools()`` is valid inside it."""

    def __init__(self, agent_id: str, *, server: Any = None):
        self.agent_id = agent_id
        self.server = server

    def __enter__(self) -> "SupervisorTools":
        raise NotImplementedError("tools: connect to brindle's MCP server")

    def __exit__(self, *exc) -> None:
        raise NotImplementedError("tools: close the MCP session and its thread")

    def tools(self) -> list[Tool]:
        """One Tool per tool the server lists for this caller, under the
        server's own name; ``run`` calls it and returns its text (an MCP
        error result as ``is_error``)."""
        raise NotImplementedError("tools: wrap the listed MCP tools")


# -- delivery ----------------------------------------------------------------


@dataclass
class TurnInput:
    text: str
    person: bool    # the person wrote it (not a worker, brindle's reminder or a notice)


def take_turn_input(db: DB, agent_id: str) -> TurnInput | None:
    """Claim the oldest queued message for supervisor ``agent_id``, or None.
    A message from the person (no sender, no ``[brindle`` tag) does what the
    prompt-submit hook does for a CLI supervisor: autopilot.user_spoke and
    visual_offers.person_spoke."""
    raise NotImplementedError("delivery: claim a message and tell the person's apart")


# -- turn end ----------------------------------------------------------------


def end_turn(db: DB, agent_id: str) -> str | None:
    """A native supervisor's turn ended: the interactive half of the Stop
    hook (agents.handle_hook "stop"). Clears unanswered permission requests,
    sweeps queued tasks (tasks.sweep), brings the goal state up to date
    (supervisor_state.refresh; no restart: the loop folds its own context),
    and asks autopilot.on_stop; a "block" reason is queued as the next turn's
    message (unless one is still unread) and returned. None when the
    supervisor may rest."""
    raise NotImplementedError("turn end: sweep, state refresh, autopilot nudge")


# -- system prompt -----------------------------------------------------------


def system_prompt(profile_prompt: str) -> str:
    """The loop's system prompt for a supervisor: the profile's prompt as
    agents._profile_for composed it (supervisor rules, autopilot guide, code
    map, other sessions), a native supervisor note (in place of the worker's
    runner.NATIVE_NOTE) and providers.DELIVERY_NOTE."""
    raise NotImplementedError("prompt: compose the supervisor's system prompt")


# -- permissions -------------------------------------------------------------


def supervisor_permissions(mode: str | None, allowed: list[str] | None,
                           brindle_tools: Iterable[str]) -> Permissions:
    """Permissions for a native supervisor: every tool in ``brindle_tools``
    (what SupervisorTools listed: the server applies its own refusals)
    allowed; anything else by ``mode`` (the profile's, else
    config.claude_permission_mode()) and ``allowed``."""
    raise NotImplementedError("permissions: allow brindle's tools, the rest by mode")


# -- launch ------------------------------------------------------------------


def supervisor_problem(profile: Profile) -> str | None:
    """Why ``profile`` can't lead a session on the native loop, or None: not
    a native profile, no usable endpoint (runner.endpoint_for), or a
    subscription login (profiles.subscription_token_problem): subscription
    logins stay in their vendors' CLIs."""
    raise NotImplementedError("launch: check the supervisor profile")


def run_supervisor(db: DB, agent_id: str, resume: str | None = None, *,
                   poll: float = 0.5, exit_when_idle: bool = False) -> int:
    """The runner for a native supervisor (runner.run_native hands an
    interactive agent here): the loop with SupervisorTools, system_prompt and
    supervisor_permissions, one turn per take_turn_input, end_turn after each.
    Same return codes as run_native."""
    raise NotImplementedError("launch: run the supervisor loop")
