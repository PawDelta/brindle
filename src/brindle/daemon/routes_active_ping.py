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
    # Off the event loop: it reads every known repo's config and can wait for the login shell.
    return JSONResponse(await _status())


async def _status() -> dict:
    from brindle import active_ping
    from brindle.service.dto import ActivePingStatusDTO

    return ActivePingStatusDTO.model_validate(await run_in_threadpool(active_ping.status, app=True)).to_json()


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


def _turns_on(data: dict) -> bool:
    """Whether ``data`` records the notice or turns something on: what an
    agent's call may never do (an opt-out always goes through)."""
    return (data.get("notice_seen") is True or data.get("enabled") is True
            or data.get("active_ping") is True or data.get("usage_stats") is True)


def _tcp_ends(scope) -> tuple[tuple[str, int], tuple[str, int]] | None:
    """The client's and the daemon's (address, port) of a TCP connection, or
    None when the request came on no socket (an in-process call)."""
    import ipaddress

    client, server = scope.get("client"), scope.get("server")
    try:
        ipaddress.ip_address(client[0])
        ipaddress.ip_address(server[0])
        return (client[0], int(client[1])), (server[0], int(server[1]))
    except (TypeError, ValueError, IndexError):
        return None


async def _agent_refusal(request: Request) -> str | None:
    """Why the caller may not record the notice or turn anything on: it is,
    or runs under, a brindle agent, or can't be checked. On the Unix socket
    the guard has refused agents already (brindle.daemon.auth); over TCP,
    where the token is all an agent would need, the connection's process is
    looked up and checked the same way. A platform that names no TCP peer
    keeps token-only, as the guard does."""
    from brindle.daemon import peer

    if peer.PEER_PID in request.scope:
        return None
    ends = _tcp_ends(request.scope)
    if ends is None or not peer.names_tcp_peers():
        return None
    pid = await run_in_threadpool(peer.tcp_peer_pid, *ends)
    if pid is None:
        return "the caller can't be checked"
    return await run_in_threadpool(peer.agent_caller, pid)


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
    if _turns_on(data):
        refused = await _agent_refusal(request)
        if refused:
            return JSONResponse({"error": f"refused: {refused}; only the person records the notice or turns "
                                          "the activity ping or usage counts on"}, status_code=403)
    # The app sends the policy version it was built with (the notice it
    # shows), never one this daemon told it: the notice counts as seen only
    # for that policy; any other, or none, is refused (409) and nothing is
    # recorded. (A switch change without the notice needs no version: an
    # opt-out always goes through.)
    if "notice_seen" in data and data.get("policy_version") != active_ping.POLICY_VERSION:
        return JSONResponse({**await _status(), "error": "The privacy policy changed: show the current notice"},
                            status_code=409)
    await run_in_threadpool(_apply, data)
    # status() can wait for the daemon's login-shell read (its opt-outs): off the event loop.
    return JSONResponse(await _status())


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
