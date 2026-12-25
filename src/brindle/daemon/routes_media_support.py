"""Adapt Media store handlers to the daemon's authenticated action routes."""

import asyncio
import json
from collections.abc import Callable
from concurrent.futures import Future
from contextlib import closing
from typing import Any
from urllib.parse import urlencode

from starlette.background import BackgroundTask
from starlette.requests import Request
from starlette.responses import JSONResponse, Response, StreamingResponse
from starlette.routing import Route

from brindle import bus, private_file
from brindle.daemon.routes_actions import _endpoint, _error
from brindle.db import DB
from brindle.media import files, settings
from brindle.media.clock import Clock, SystemClock
from brindle.media.server_client import LOCAL_STORE, STORE_PARAM, MediaServerClient, require_store, store_identity
from brindle.media.store import MediaStore
from brindle.service.errors import ServiceError

_JSON_LIMIT = 2 * 1024**2
_CHUNK_SIZE = 64 * 1024
_SOURCE_PARAM = "_media_source"
_SWITCH_PATH = "/v1/media/switch"
_MODEL_ROUTES = {
    "/v1/media/composer/ask",
    "/v1/media/email/drafts",
    "/v1/media/email/versions",
    "/v1/media/launches",               # may write the launch's email
    "/v1/media/launches/tell",          # reads the sentence
    "/v1/media/missed/{id}/draft",
    "/v1/media/today/draft",
    "/v1/media/topics/{id}/draft",
}


async def _remote_response(client: MediaServerClient, request: Request, route_path: str) -> Response:
    limit = max(files.LIMITS.values()) if route_path == "/v1/media/files" else _JSON_LIMIT
    output = private_file.open_temp()
    try:
        with private_file.open_temp() as body:
            has_body = request.method not in ("GET", "HEAD")
            if has_body:
                size = 0
                async for chunk in request.stream():
                    size += len(chunk)
                    if size > limit:
                        raise ServiceError("too_large", "The Media request exceeds the size limit.", 413)
                    await asyncio.to_thread(body.write, chunk)
                body.seek(0)
            status, content_type = await asyncio.to_thread(
                client.request, request.method, request.url.path.removeprefix("/v1"),
                urlencode([(k, v) for k, v in request.query_params.multi_items() if k not in (_SOURCE_PARAM, STORE_PARAM)]),
                body if has_body else None, request.headers.get("Content-Type", "application/json"), output,
                model_backed=request.method == "POST" and route_path in _MODEL_ROUTES,
            )
        if status >= 400:
            error = client.response_error(status, output)
            output.close()
            return _error(error)
        if route_path == _SWITCH_PATH and request.method == "GET":
            with output:
                try:
                    state = json.load(output)
                except ValueError:
                    state = None
            if not isinstance(state, dict) or not isinstance(state.get("enabled"), bool):
                raise ServiceError("media_server", "The server returned an invalid Media switch.", 502)
            return JSONResponse({"enabled": state["enabled"], "available": True},
                                headers={"Cache-Control": "private, no-store"})
        return StreamingResponse(
            iter(lambda: output.read(_CHUNK_SIZE), b""), status, media_type=content_type,
            headers={"Cache-Control": "private, no-store"}, background=BackgroundTask(output.close),
        )
    except BaseException:
        output.close()
        raise


# The session changes the daemon has received and not ended. A client that goes away doesn't end one.
_session_changes: set[Future] = set()


async def _session_change(endpoint: Callable, request: Request) -> Response:
    change: Future = Future()
    change.set_running_or_notify_cancel()       # a reader that gives up can't cancel it
    _session_changes.add(change)
    try:
        return await endpoint(request)
    finally:
        _session_changes.discard(change)
        change.set_result(None)


def with_media_server(route: Route) -> Route:
    """Require staff before routing to the Media server or the local engine."""
    session = route.path == "/v1/media/server/session"
    local_only = session or route.path.startswith(("/v1/media/release-link", "/v1/media/connect/"))

    async def endpoint(request: Request) -> Response:
        if session and request.method not in ("GET", "HEAD"):
            return await _session_change(serve, request)
        return await serve(request)

    async def serve(request: Request) -> Response:
        reads = request.method in ("GET", "HEAD")
        read_switch = route.path == _SWITCH_PATH and reads
        # The store this write was meant for. An older caller names none: take the one selected as the write arrives,
        # before staff or keychain work can yield to a session change.
        expected = None if reads or local_only else request.query_params.get(STORE_PARAM)
        if expected is None and not (reads or local_only or route.path == _SWITCH_PATH):
            expected = store_identity()
        try:
            await asyncio.to_thread(settings.require_staff)
        except ServiceError as error:
            if read_switch:
                return JSONResponse({"enabled": False, "available": False})
            return _error(error)
        try:
            if local_only:
                if session and reads:
                    # The app reads the store when a change's reply is lost: answer once that change has ended.
                    for change in tuple(_session_changes):
                        await asyncio.wrap_future(change)
                return await route.endpoint(request)
            if request.query_params.get(_SOURCE_PARAM) != "server-if-connected":
                selected = store_identity()
                require_store(expected, selected)
                if selected != LOCAL_STORE and not read_switch:
                    return _error(ServiceError("conflict", "The Media server is connected.", 409))
                return await route.endpoint(request)
            client = await asyncio.to_thread(MediaServerClient.connected)
            require_store(expected, client.revision if client is not None else LOCAL_STORE)
            if client is None:
                return await route.endpoint(request)
            return await _remote_response(client, request, route.path)
        except ServiceError as error:
            return _error(error)

    return Route(route.path, endpoint, methods=route.methods, name=route.name)


def publish_drafts_changed() -> None:
    db = DB()
    with closing(db.conn):
        bus.publish(db, "inbox.changed")
        bus.publish(db, "media.drafts_changed")


def media_endpoint(handler: Callable[[MediaStore, Clock, dict, dict], Any], *, event: str | None = None):
    def action(db: DB, params: dict, body: dict) -> Any:
        with closing(MediaStore()) as store:
            try:
                result = handler(store, SystemClock(), params, body)
            except NotImplementedError as exc:
                raise ServiceError("not_implemented", str(exc), 501) from None
        if event:
            bus.publish(db, event)
        return result

    action.__name__ = handler.__name__
    return _endpoint(action)
