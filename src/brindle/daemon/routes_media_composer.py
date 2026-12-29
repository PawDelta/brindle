"""The post editor's two engine calls.

GET /v1/media/networks answers what each network accepts (length, picture or video, title) from
brindle.media.networks, so a network added there is previewable and checked in the editor with no app change.
POST /v1/media/composer/ask takes {text, request, platform?} and answers {text}: the post as the request asks it
changed. The caller shows the difference and the person keeps or undoes it.
GET /v1/media/composer/unposted lists recent source items not yet used in a post or draft.
POST /v1/media/sources/{id}/draft takes {platform?, itemId?} and answers {text, sourceItemIds, sourceRules}: a first version from what
that source holds, under its quoting rule. The caller saves the ids and rules with the post, which holds the post to that
rule when it is scheduled and sent.
"""

import asyncio
from contextlib import closing

from starlette.requests import Request
from starlette.responses import FileResponse, JSONResponse, Response
from starlette.routing import Route

from brindle.daemon.routes_actions import _error
from brindle.daemon.routes_media_support import media_endpoint
from brindle.media import composer, entry, files, settings
from brindle.media.clock import Clock
from brindle.media.store import MediaStore
from brindle.service.errors import ServiceError


def _media_on() -> bool:
    with closing(MediaStore()) as store:
        return settings.is_enabled(store)


async def add_file(request: Request) -> Response:
    """POST /v1/media/files: the body is the picture or video itself; answers {url, kind} for the post to carry."""
    if not await asyncio.to_thread(_media_on):
        return _error(ServiceError("conflict", "Media is off", 409))
    upload = await asyncio.to_thread(files.Upload)
    try:
        async for chunk in request.stream():
            await asyncio.to_thread(upload.write, chunk)
        url = await asyncio.to_thread(upload.keep)
    except OverflowError as error:
        return _error(ServiceError("too_large", str(error), 413))
    except ValueError as error:
        return _error(ServiceError("invalid", str(error), 415))
    finally:
        upload.drop()
    return JSONResponse({"url": url, "kind": files.kind_of(url).value})


async def get_file(request: Request) -> Response:
    """GET /v1/media/files/{name}: a file added here, for the editor to show."""
    url = files.SCHEME + request.path_params["name"]
    try:
        path = await asyncio.to_thread(files.path_of, url)
    except ValueError as error:
        return _error(ServiceError("not_found", str(error), 404))
    return FileResponse(path, media_type=files.content_type(url))


def get_networks(store: MediaStore, clock: Clock, params: dict, body: dict) -> dict:
    return composer.rules_table()


def ask_media(store: MediaStore, clock: Clock, params: dict, body: dict) -> dict:
    return composer.ask(store, body, composer.ModelRewriter())


def draft_source(store: MediaStore, clock: Clock, params: dict, body: dict) -> dict:
    return entry.draft_from_source(store, params["id"], body.get("platform", "x"), clock, body.get("itemId"))


def unposted(store: MediaStore, clock: Clock, params: dict, body: dict) -> dict:
    return entry.unposted_items(store, clock)


ROUTES = [
    Route("/v1/media/networks", media_endpoint(get_networks), methods=["GET"]),
    Route("/v1/media/composer/ask", media_endpoint(ask_media), methods=["POST"]),
    Route("/v1/media/composer/unposted", media_endpoint(unposted), methods=["GET"]),
    Route("/v1/media/sources/{id}/draft", media_endpoint(draft_source), methods=["POST"]),
    Route("/v1/media/files", add_file, methods=["POST"]),
    Route("/v1/media/files/{name}", get_file, methods=["GET"]),
]
