"""The seven Team chat verbs a member's supervisor gets as local tools
(docs/design/team-chat/spec.md, section 5.10). Each takes a dict of arguments and returns text;
``mcp_server.py`` and ``native/tools.py`` register each once (card s2). Card l2 adds the ``files``
argument of ``team_post_message`` and the Library area of ``team_propose``, card r2 its rules and
learnings areas, each in its own function.
"""

from __future__ import annotations

from typing import Any

from brindle.chat_stub import NotBuilt

Args = dict[str, Any]

VERBS = ("team_search", "team_read", "team_list", "team_propose", "team_post_message",
         "team_send_work_request", "team_request_status")


def team_search(args: Args) -> str:
    raise NotBuilt("s2", "chat_verbs.team_search")


def team_read(args: Args) -> str:
    raise NotBuilt("s2", "chat_verbs.team_read")


def team_list(args: Args) -> str:
    raise NotBuilt("s2", "chat_verbs.team_list")


def team_propose(args: Args) -> str:
    """Dispatches on ``area``: ``rules`` and ``learnings`` to :func:`propose_rules` (r2), ``library``
    to :func:`propose_library` (l2). An area whose card is not built answers with that marker."""
    raise NotBuilt("s2", "chat_verbs.team_propose")


def team_post_message(args: Args) -> str:
    raise NotBuilt("s2", "chat_verbs.team_post_message")


def team_send_work_request(args: Args) -> str:
    raise NotBuilt("s2", "chat_verbs.team_send_work_request")


def team_request_status(args: Args) -> str:
    raise NotBuilt("s2", "chat_verbs.team_request_status")


# -- l2 ---------------------------------------------------------------------------------------------


def post_files(args: Args) -> list[str]:
    """The ``files`` of ``team_post_message``: each asked for first (section 5.16), masked, queued."""
    raise NotBuilt("l2", "chat_verbs.post_files")


def propose_library(args: Args) -> str:
    raise NotBuilt("l2", "chat_verbs.propose_library")


# -- r2 ---------------------------------------------------------------------------------------------


def propose_rules(args: Args) -> str:
    """The ``rules`` and ``learnings`` areas of ``team_propose`` (section 5.17)."""
    raise NotBuilt("r2", "chat_verbs.propose_rules")
