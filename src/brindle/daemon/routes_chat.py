"""The daemon's Team chat routes for the app (docs/design/team-chat/spec.md, section 5.6).

Each handler is a plain ``(db, params, body)`` function wrapped by ``_endpoint``, as the routing-goal
routes are; a stub answers 501 ``not_built`` through it. ``src/brindle/daemon/app.py`` registers
``CHAT_ROUTES`` once (card c1). One section per card, each with its own entries (section 3.1).
Request and reply bodies are the ``Chat*DTO`` classes each card adds to ``service/dto.py``.
"""

from __future__ import annotations

from typing import Any

from starlette.routing import Route

from brindle.chat_stub import NotBuilt
from brindle.daemon.routes_actions import _endpoint
from brindle.db import DB

Body = dict[str, Any]
Params = dict[str, str]


# -- c1: state, messages, conversations, members, people, search, outbox -----------------------------


def chat_state(db: DB, params: Params, body: Body) -> dict:
    raise NotBuilt("c1", "routes_chat.chat_state")


def chat_messages(db: DB, params: Params, body: Body) -> dict:
    raise NotBuilt("c1", "routes_chat.chat_messages")


def chat_thread(db: DB, params: Params, body: Body) -> dict:
    raise NotBuilt("c1", "routes_chat.chat_thread")


def chat_send(db: DB, params: Params, body: Body) -> Any:
    raise NotBuilt("c1", "routes_chat.chat_send")


def chat_edit(db: DB, params: Params, body: Body) -> Any:
    raise NotBuilt("c1", "routes_chat.chat_edit")


def chat_delete(db: DB, params: Params, body: Body) -> Any:
    raise NotBuilt("c1", "routes_chat.chat_delete")


def chat_create_conv(db: DB, params: Params, body: Body) -> dict:
    raise NotBuilt("c1", "routes_chat.chat_create_conv")


def chat_patch_conv(db: DB, params: Params, body: Body) -> dict:
    raise NotBuilt("c1", "routes_chat.chat_patch_conv")


def chat_members(db: DB, params: Params, body: Body) -> dict:
    raise NotBuilt("c1", "routes_chat.chat_members")


def chat_add_member(db: DB, params: Params, body: Body) -> dict:
    raise NotBuilt("c1", "routes_chat.chat_add_member")


def chat_remove_member(db: DB, params: Params, body: Body) -> dict:
    raise NotBuilt("c1", "routes_chat.chat_remove_member")


def chat_links(db: DB, params: Params, body: Body) -> dict:
    raise NotBuilt("c1", "routes_chat.chat_links")


def chat_people(db: DB, params: Params, body: Body) -> dict:
    raise NotBuilt("c1", "routes_chat.chat_people")


def chat_search(db: DB, params: Params, body: Body) -> dict:
    raise NotBuilt("c1", "routes_chat.chat_search")


def chat_outbox_discard(db: DB, params: Params, body: Body) -> dict:
    raise NotBuilt("c1", "routes_chat.chat_outbox_discard")


def chat_outbox_send(db: DB, params: Params, body: Body) -> Any:
    raise NotBuilt("c1", "routes_chat.chat_outbox_send")


# -- c2: read markers, preferences, me -----------------------------------------------------------------


def chat_read(db: DB, params: Params, body: Body) -> dict:
    raise NotBuilt("c2", "routes_chat.chat_read")


def chat_prefs(db: DB, params: Params, body: Body) -> dict:
    raise NotBuilt("c2", "routes_chat.chat_prefs")


def chat_me(db: DB, params: Params, body: Body) -> dict:
    raise NotBuilt("c2", "routes_chat.chat_me")


# -- s2: supervisors' sessions -------------------------------------------------------------------------


def chat_work(db: DB, params: Params, body: Body) -> dict:
    raise NotBuilt("s2", "routes_chat.chat_work")


def chat_session_private(db: DB, params: Params, body: Body) -> dict:
    raise NotBuilt("s2", "routes_chat.chat_session_private")


def chat_session_tag(db: DB, params: Params, body: Body) -> dict:
    raise NotBuilt("s2", "routes_chat.chat_session_tag")


def chat_session_tell(db: DB, params: Params, body: Body) -> dict:
    raise NotBuilt("s2", "routes_chat.chat_session_tell")


def chat_session_log(db: DB, params: Params, body: Body) -> dict:
    raise NotBuilt("s2", "routes_chat.chat_session_log")


def chat_session_log_delete(db: DB, params: Params, body: Body) -> dict:
    raise NotBuilt("s2", "routes_chat.chat_session_log_delete")


# -- l2: files and the Library -------------------------------------------------------------------------


def chat_upload(db: DB, params: Params, body: Body) -> dict:
    raise NotBuilt("l2", "routes_chat.chat_upload")


def chat_file(db: DB, params: Params, body: Body) -> Any:
    raise NotBuilt("l2", "routes_chat.chat_file")


def chat_library_links(db: DB, params: Params, body: Body) -> dict:
    raise NotBuilt("l2", "routes_chat.chat_library_links")


def chat_library_access(db: DB, params: Params, body: Body) -> dict:
    raise NotBuilt("l2", "routes_chat.chat_library_access")


# -- r2: the board order and rule suggestions ----------------------------------------------------------


def chat_order(db: DB, params: Params, body: Body) -> dict:
    raise NotBuilt("r2", "routes_chat.chat_order")


def chat_put_order(db: DB, params: Params, body: Body) -> Any:
    raise NotBuilt("r2", "routes_chat.chat_put_order")


def chat_decide(db: DB, params: Params, body: Body) -> dict:
    raise NotBuilt("r2", "routes_chat.chat_decide")


# -- a3: work requests and outside agents --------------------------------------------------------------


def chat_requests(db: DB, params: Params, body: Body) -> dict:
    raise NotBuilt("a3", "routes_chat.chat_requests")


def chat_request(db: DB, params: Params, body: Body) -> dict:
    raise NotBuilt("a3", "routes_chat.chat_request")


def chat_act(db: DB, params: Params, body: Body) -> dict:
    raise NotBuilt("a3", "routes_chat.chat_act")


def chat_agents(db: DB, params: Params, body: Body) -> dict:
    raise NotBuilt("a3", "routes_chat.chat_agents")


def chat_create_agent(db: DB, params: Params, body: Body) -> dict:
    raise NotBuilt("a3", "routes_chat.chat_create_agent")


def chat_patch_agent(db: DB, params: Params, body: Body) -> dict:
    raise NotBuilt("a3", "routes_chat.chat_patch_agent")


def chat_revoke_agent(db: DB, params: Params, body: Body) -> dict:
    raise NotBuilt("a3", "routes_chat.chat_revoke_agent")


def chat_rotate_agent(db: DB, params: Params, body: Body) -> dict:
    raise NotBuilt("a3", "routes_chat.chat_rotate_agent")


# -- b2: Slack -----------------------------------------------------------------------------------------


def chat_slack_connect(db: DB, params: Params, body: Body) -> dict:
    raise NotBuilt("b2", "routes_chat.chat_slack_connect")


def chat_slack_disconnect(db: DB, params: Params, body: Body) -> dict:
    raise NotBuilt("b2", "routes_chat.chat_slack_disconnect")


def chat_slack_link_channel(db: DB, params: Params, body: Body) -> dict:
    raise NotBuilt("b2", "routes_chat.chat_slack_link_channel")


def chat_slack_unlink_channel(db: DB, params: Params, body: Body) -> dict:
    raise NotBuilt("b2", "routes_chat.chat_slack_unlink_channel")


def chat_slack_link_user(db: DB, params: Params, body: Body) -> dict:
    raise NotBuilt("b2", "routes_chat.chat_slack_link_user")


def chat_slack_unlink_user(db: DB, params: Params, body: Body) -> dict:
    raise NotBuilt("b2", "routes_chat.chat_slack_unlink_user")


def _r(path: str, fn, method: str) -> Route:
    return Route(f"/v1/chat{path}", _endpoint(fn), methods=[method])


CONV = "/conversations/{conv}"
SESSION = "/sessions/{root:path}"

CHAT_ROUTES = [
    # c1
    _r("", chat_state, "GET"),
    _r(f"{CONV}/messages", chat_messages, "GET"),
    _r(f"{CONV}/threads/{{root}}", chat_thread, "GET"),
    _r(f"{CONV}/messages", chat_send, "POST"),
    _r(f"{CONV}/messages/{{seq}}", chat_edit, "PATCH"),
    _r(f"{CONV}/messages/{{seq}}", chat_delete, "DELETE"),
    _r("/conversations", chat_create_conv, "POST"),
    _r(CONV, chat_patch_conv, "PATCH"),
    _r(f"{CONV}/members", chat_members, "GET"),
    _r(f"{CONV}/members", chat_add_member, "POST"),
    _r(f"{CONV}/members", chat_remove_member, "DELETE"),
    _r(f"{CONV}/links", chat_links, "PUT"),
    _r("/people", chat_people, "GET"),
    _r("/search", chat_search, "GET"),
    _r("/outbox/{client_id}", chat_outbox_discard, "DELETE"),
    _r("/outbox/{client_id}/send", chat_outbox_send, "POST"),
    # c2
    _r(f"{CONV}/read", chat_read, "PUT"),
    _r(f"{CONV}/prefs", chat_prefs, "PUT"),
    _r("/me", chat_me, "PUT"),
    # s2
    _r(f"{CONV}/work", chat_work, "GET"),
    _r("/sessions/{owner}/{device}/{session}/log", chat_session_log, "GET"),
    _r(f"{SESSION}/private", chat_session_private, "PUT"),
    _r(f"{SESSION}/tag", chat_session_tag, "PATCH"),
    _r(f"{SESSION}/tell", chat_session_tell, "POST"),
    _r(f"{SESSION}/log", chat_session_log_delete, "DELETE"),
    # l2
    _r(f"{CONV}/files", chat_upload, "POST"),
    _r("/files/{file}", chat_file, "GET"),
    _r("/library/{doc}/links", chat_library_links, "GET"),
    _r("/library/{doc}/access-request", chat_library_access, "POST"),
    # r2
    _r(f"{CONV}/order", chat_order, "GET"),
    _r(f"{CONV}/order", chat_put_order, "PUT"),
    _r("/suggestions/{suggestion}/decide", chat_decide, "POST"),
    # a3
    _r("/requests", chat_requests, "GET"),
    _r("/requests/{request}", chat_request, "GET"),
    _r("/requests/{request}/act", chat_act, "POST"),
    _r("/agents", chat_agents, "GET"),
    _r("/agents", chat_create_agent, "POST"),
    _r("/agents/{agent}", chat_patch_agent, "PATCH"),
    _r("/agents/{agent}", chat_revoke_agent, "DELETE"),
    _r("/agents/{agent}/rotate", chat_rotate_agent, "POST"),
    # b2
    _r("/slack/connect", chat_slack_connect, "POST"),
    _r("/slack", chat_slack_disconnect, "DELETE"),
    _r(f"{CONV}/slack", chat_slack_link_channel, "PUT"),
    _r(f"{CONV}/slack", chat_slack_unlink_channel, "DELETE"),
    _r("/slack/users/link", chat_slack_link_user, "POST"),
    _r("/slack/users/me", chat_slack_unlink_user, "DELETE"),
]
