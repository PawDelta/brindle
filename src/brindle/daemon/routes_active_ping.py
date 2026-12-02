"""The desktop app's privacy notice, daily active ping, usage counts' switch
and funnel steps."""

from starlette.concurrency import run_in_threadpool
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route

_UPDATE_KEYS = {"notice_seen", "enabled", "active_ping", "usage_stats", "policy_version"}


async def _body(request: Request) -> object:
    if not (await request.body()).strip():
        return {}
    try:
        return await request.json()
    except ValueError:
        return None


async def get_status(request: Request) -> JSONResponse:
    from brindle import active_ping

    # Off the event loop: it reads every known repo's config and can wait for the login shell.
    return JSONResponse(await run_in_threadpool(active_ping.status, app=True))


def _apply(data: dict) -> None:
    from brindle import active_ping

    # "active_ping" is the contract's name for the app's switch, "enabled" the older one.
    enabled = data.get("enabled", data.get("active_ping"))
    if enabled is False:
        # The Settings switch off: purge, ask the server to forget this install, new id.
        active_ping.forget(turn_off=True, app=True)
        enabled = None
    # An explicit turn-on (the Settings switch) clears a kept environment
    # opt-out, as `brindle privacy on` does; a variable still set where the
    # daemon reads it is seen, and kept, again.
    active_ping.update(notice_seen=data.get("notice_seen") is True, enabled=enabled,
                       clear_environment_opt_out=enabled is True, usage_stats=data.get("usage_stats"))
    if data.get("notice_seen") is True:
        # A step that waited for the notice (the app's first open) goes a
        # random while from now (its own), never right beside it.
        active_ping.schedule_funnel()


async def update(request: Request) -> JSONResponse:
    from brindle import active_ping

    data = await _body(request)
    if (not isinstance(data, dict) or set(data) - _UPDATE_KEYS
            or ("notice_seen" in data and data["notice_seen"] is not True)
            or any(key in data and not isinstance(data[key], bool) for key in ("enabled", "active_ping", "usage_stats"))
            or ("enabled" in data and "active_ping" in data and data["enabled"] != data["active_ping"])
            or ("policy_version" in data and not isinstance(data["policy_version"], str))):
        return JSONResponse({"error": "Expected notice_seen: true with its policy_version, and/or a boolean "
                                      "enabled (or active_ping) or usage_stats"}, status_code=400)
    # The app sends the policy version it was built with (the notice it
    # shows), never one this daemon told it: the notice counts as seen only
    # for that policy; any other, or none, is refused (409) and nothing is
    # recorded. (A switch change without the notice needs no version: an
    # opt-out always goes through.)
    if "notice_seen" in data and data.get("policy_version") != active_ping.POLICY_VERSION:
        status = await run_in_threadpool(active_ping.status, app=True)
        return JSONResponse({**status, "error": "The privacy policy changed: show the current notice"},
                            status_code=409)
    await run_in_threadpool(_apply, data)
    # status() can wait for the daemon's login-shell read (its opt-outs): off the event loop.
    return JSONResponse(await run_in_threadpool(active_ping.status, app=True))


async def send(request: Request) -> JSONResponse:
    from brindle import active_ping

    data = await _body(request)
    if (not isinstance(data, dict) or set(data) - {"surface", "version"}
            or data.get("surface", "app") != "app"
            or ("version" in data and not isinstance(data["version"], str))):
        return JSONResponse({"error": 'Expected {"surface": "app", "version": "<app version>"}'}, status_code=400)
    # The app's session learns the staff answer now (it reads the credentials);
    # the send itself goes out a random while later and reads only what was kept.
    await run_in_threadpool(active_ping.app_trigger, data.get("version"))
    return JSONResponse({"ok": True})


def _funnel(step: str) -> bool:
    from brindle import active_ping

    recorded = active_ping.record_funnel(step)
    if recorded:
        # Learned now, by the request; the step goes a random while later
        # (its own, from APP_DELAY), never beside the sign-in calls that
        # marked it. A funnel sender this process has waiting takes it.
        active_ping.learn_staff()
        active_ping.schedule_funnel()
    return recorded


async def funnel(request: Request) -> JSONResponse:
    from brindle import active_ping

    data = await _body(request)
    if not isinstance(data, dict) or set(data) != {"step"} or data["step"] not in active_ping.FUNNEL_STEPS:
        return JSONResponse({"error": f"Expected {{\"step\": ...}}, one of {', '.join(active_ping.FUNNEL_STEPS)}"},
                            status_code=400)
    # Recorded once per install, never while the ping is off; sent once the
    # notice is seen (now, or right after it).
    recorded = await run_in_threadpool(_funnel, data["step"])
    return JSONResponse({"recorded": recorded})


ROUTES = [
    Route("/v1/active-ping", get_status, methods=["GET"]),
    Route("/v1/active-ping", update, methods=["POST"]),
    Route("/v1/active-ping/send", send, methods=["POST"]),
    Route("/v1/active-ping/funnel", funnel, methods=["POST"]),
]
