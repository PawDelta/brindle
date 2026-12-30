"""The person's setup of the declarative coding CLIs (brindle.coding_tools),
kept in ``coding-tools.json``, which :meth:`CodingProvider.user_setup` reads.

``GET /v1/coding-tools`` answers ``{"tools": [...]}``: each tool, the sign-in
types it allows, whether it asks to trust brindle's worktrees, and what is
chosen. ``PATCH /v1/coding-tools/{tool}`` takes ``auth`` and/or
``trust_worktree`` and answers that tool. A person's route: daemon.auth refuses
agents.
"""

from __future__ import annotations

from typing import Any

from starlette.routing import Route

from brindle.coding_tools import SPECS
from brindle.coding_tools.provider import CodingProvider, ToolSpec
from brindle.daemon.routes_actions import _endpoint
from brindle.db import DB
from brindle.service.errors import ServiceError


def _allowed(spec: ToolSpec) -> frozenset[str]:
    return spec.terms.allowed_auth if spec.terms else frozenset()


def _tool(spec: ToolSpec) -> dict:
    auth, trust_worktree = CodingProvider(spec).user_setup()
    return {"name": spec.name, "title": spec.title, "allowed_auth": sorted(_allowed(spec)),
            "worktree_consent": bool(spec.worktree_consent),
            "auth": auth if auth in _allowed(spec) else None,     # a launch refuses any other: not set up
            "trust_worktree": trust_worktree}


def get_coding_tools(db: DB, params: dict, body: dict) -> Any:
    return {"tools": [_tool(spec) for spec in SPECS]}


def patch_coding_tool(db: DB, params: dict, body: dict) -> Any:
    spec = next((s for s in SPECS if s.name == params["tool"]), None)
    if spec is None:
        raise ServiceError("not_found", f"no coding tool {params['tool']}", 404)
    if not body or body.keys() - {"auth", "trust_worktree"}:
        raise ServiceError("invalid", "give auth, trust_worktree, or both")
    if "auth" in body and (not isinstance(body["auth"], str) or body["auth"] not in _allowed(spec)):
        raise ServiceError("invalid", f"{spec.title} sign-in types: {', '.join(sorted(_allowed(spec)))}")
    if "trust_worktree" in body and not (spec.worktree_consent and isinstance(body["trust_worktree"], bool)):
        raise ServiceError("invalid", "trust_worktree is true or false, for a tool that asks for it")
    try:
        CodingProvider(spec).save_user_setup(body)
    except (OSError, ValueError) as e:
        raise ServiceError("unreadable", f"coding-tools.json couldn't be saved, so it was left as it was: {e}",
                           422) from None
    return _tool(spec)


ROUTES = [
    Route("/v1/coding-tools", _endpoint(get_coding_tools), methods=["GET"]),
    Route("/v1/coding-tools/{tool}", _endpoint(patch_coding_tool), methods=["PATCH"]),
]
