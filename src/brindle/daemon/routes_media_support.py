"""Adapt Media store handlers to the daemon's authenticated action routes."""

import asyncio
import json
from collections.abc import Callable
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
from brindle.media.server_client import MediaServerClient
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
                urlencode([(k, v) for k, v in request.query_params.multi_items() if k != _SOURCE_PARAM]),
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


def with_media_server(route: Route) -> Route:
    """Require staff before routing to the Media server or the local engine."""
    local_only = (route.path.startswith(("/v1/media/release-link", "/v1/media/connect/"))
                  or route.path == "/v1/media/server/session")

    async def endpoint(request: Request) -> Response:
        read_switch = route.path == _SWITCH_PATH and request.method in ("GET", "HEAD")
        writes_store = not local_only and route.path != _SWITCH_PATH and request.method not in ("GET", "HEAD")
        # Snapshot the marker before staff or keychain work can yield to a session change.
        revision = _session_revision() if writes_store else None
        try:
            await asyncio.to_thread(settings.require_staff)
        except ServiceError as error:
            if read_switch:
                return JSONResponse({"enabled": False, "available": False})
            return _error(error)
        try:
            if local_only:
                return await route.endpoint(request)
            if request.query_params.get(_SOURCE_PARAM) != "server-if-connected":
                if writes_store:
                    _require_same_store(revision, _session_revision())
                    connected = revision is not None
                else:
                    connected = not read_switch and settings.server_session_path().exists()
                if connected:
                    return _error(ServiceError("conflict", "The Media server is connected.", 409))
                return await route.endpoint(request)
            client = await asyncio.to_thread(MediaServerClient.connected)
            if writes_store:
                _require_same_store(revision, client.revision if client is not None else None)
            if client is None:
                return await route.endpoint(request)
            return await _remote_response(client, request, route.path)
        except ServiceError as error:
            return _error(error)

    return Route(route.path, endpoint, methods=route.methods, name=route.name)


def _session_revision() -> str | None:
    try:
        return settings.server_session_path().read_text(encoding="ascii")
    except FileNotFoundError:
        return None


def _require_same_store(original: str | None, selected: str | None) -> None:
    if original != selected:
        raise ServiceError("media_store_changing", "The Media store changed while the request was in progress.", 409)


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
