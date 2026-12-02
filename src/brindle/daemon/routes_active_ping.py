"""The desktop app's privacy notice and daily active ping."""

from starlette.concurrency import run_in_threadpool
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route


async def get_status(request: Request) -> JSONResponse:
    from brindle import active_ping

    # Off the event loop: it reads every known repo's config and can wait for the login shell.
    return JSONResponse(await run_in_threadpool(active_ping.status, app=True))


async def update(request: Request) -> JSONResponse:
    from brindle import active_ping

    try:
        data = await request.json()
    except ValueError:
        data = None
    if (not isinstance(data, dict) or set(data) - {"notice_seen", "enabled"}
            or ("notice_seen" in data and data["notice_seen"] is not True)
            or ("enabled" in data and not isinstance(data["enabled"], bool))):
        return JSONResponse({"error": "Expected notice_seen: true and/or a boolean enabled"},
                            status_code=400)
    await run_in_threadpool(active_ping.update, **data)
    # status() can wait for the daemon's login-shell read (its opt-outs): off the event loop.
    return JSONResponse(await run_in_threadpool(active_ping.status, app=True))


async def send(request: Request) -> JSONResponse:
    from brindle import active_ping

    active_ping.send_in_background(app=True)
    return JSONResponse({"ok": True})


ROUTES = [
    Route("/v1/active-ping", get_status, methods=["GET"]),
    Route("/v1/active-ping", update, methods=["POST"]),
    Route("/v1/active-ping/send", send, methods=["POST"]),
]
