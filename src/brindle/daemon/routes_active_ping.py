"""The desktop app's privacy notice, daily active ping, usage counts' switch
and funnel steps."""

import re
from contextlib import closing

from starlette.concurrency import run_in_threadpool
from starlette.exceptions import HTTPException
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route

from brindle.daemon import peer
from brindle.daemon.auth import CALLER_UNCHECKED, TELEMETRY_CALLER_CHECK

_UPDATE_KEYS = {"notice_seen", "enabled", "active_ping", "usage_stats", "policy_version"}
_APP_UNVERIFIED = "privacy_app_unverified"


async def _body(request: Request) -> object:
    if not (await request.body()).strip():
        return {}
    try:
        return await request.json()
    except ValueError:
        return None


async def get_status(request: Request) -> JSONResponse:
    # Off the event loop: it reads every known repo's config and can wait for the login shell.
    return JSONResponse(await _status(request))


def _unnamed_wsl_caller(request: Request) -> bool:
    """A request over TCP to a daemon in WSL from a process WSL can't see:
    the Windows app's. update refuses its notice record (no caller to check:
    privacy_wsl_terminal_required), so the WSL terminal shows the notice."""
    ends = request.scope.get(peer.PEER_TCP)
    if ends is None or peer.PEER_PID in request.scope:
        return False
    from brindle.providers import is_wsl

    return is_wsl() and (not peer.names_tcp_peers() or peer.tcp_peer_pid(*ends) is None)


async def _status(request: Request) -> dict:
    from brindle import active_ping
    from brindle.service.dto import ActivePingStatusDTO

    status = await run_in_threadpool(active_ping.status, app=True)
    in_terminal = await run_in_threadpool(_unnamed_wsl_caller, request)
    return ActivePingStatusDTO.model_validate({**status, "notice_in_terminal": in_terminal}).to_json()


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
    # A turn-on already passed the desktop executable and agent checks.
    active_ping.update(notice_seen=data.get("notice_seen") is True, enabled=enabled,
                       clear_environment_opt_out=enabled is True, usage_stats=data.get("usage_stats"),
                       caller_checked=True)
    if data.get("notice_seen") is True:
        # A step that waited for the notice (the app's first open) goes a
        # random while from now (its own), never right beside it.
        active_ping.schedule_funnel()
        # The signed-in account keeps it: the person's other machines don't show it again.
        active_ping._detach(active_ping.sync_account)


async def _agent_refusal(request: Request, *, identified_only: bool = False) -> str | None:
    """Why the caller may not record the notice or turn anything on. The
    desktop app uses this route, and the CLI changes the settings locally.
    Turn-ons require the app executable and an agent check on both transports.
    On the Unix socket the kernel names the caller. Over TCP the far end of the
    connection's own socket (peer.PEER_TCP, never the scope's "client",
    which a forwarding header can rewrite) is looked up and checked the
    same way, including refusing an unreadable caller or a failed pane
    snapshot. A turn-on with no process to check (no socket named, a
    platform that can't name a TCP peer, a lookup that finds nobody) is
    refused. Then, on either transport, a caller whose environment (or an
    ancestor's) shows a coding agent's marker (CLAUDECODE, CODEX_SANDBOX,
    ...: active_ping.agent_marker), or that runs under a coding agent's
    CLI, is refused too (peer.coding_agent_refusal). That walk is best
    effort: it refuses the agents it detects, and an agent that hides how
    it was started can avoid detection. ``identified_only`` is for sends and
    funnel steps. Those may proceed without a named caller or the app executable,
    and the Unix socket guard already checks them for brindle agents."""
    unknown = None if identified_only else _APP_UNVERIFIED
    pid = request.scope.get(peer.PEER_PID)
    tcp = pid is None
    if tcp:
        ends = request.scope.get(peer.PEER_TCP)
        if ends is None or not peer.names_tcp_peers():
            return unknown
        pid = await run_in_threadpool(peer.tcp_peer_pid, *ends)
        if pid is None:
            return unknown
    if not identified_only:
        refused = await request.scope[TELEMETRY_CALLER_CHECK](pid)
        if refused == CALLER_UNCHECKED:
            raise HTTPException(503, "caller verification is temporarily unavailable")
        if refused:
            return refused
        if not await run_in_threadpool(peer.desktop_app_caller, pid):
            return _APP_UNVERIFIED
    elif tcp:
        try:
            refused = await run_in_threadpool(peer.agent_caller, pid)
        except Exception:  # noqa: BLE001 - refuse an unchecked caller without exposing process data
            raise HTTPException(503, "caller verification is temporarily unavailable") from None
        if refused:
            return refused
    why = await run_in_threadpool(peer.coding_agent_refusal, pid)
    return None if why is None else _the_caller(why)


def _the_caller(why: str) -> str:
    """A refusal said of the caller: peer's "it runs under ..." as "the caller runs under ..."."""
    return f"the caller {why.removeprefix('it ')}" if why.startswith("it ") else why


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
    commands = []
    if any(data.get(key) is True for key in ("notice_seen", "enabled", "active_ping")):
        commands.append("brindle privacy on")
    if data.get("usage_stats") is True:
        commands.append("brindle usage-stats on")
    if commands:
        refused = await _agent_refusal(request)
        if refused:
            if peer.PEER_TCP in request.scope and peer.PEER_PID not in request.scope:
                from brindle.providers import is_wsl

                if is_wsl():
                    return JSONResponse({"error": {
                        "code": "privacy_wsl_terminal_required",
                        "message": f"Turn this on with {' and '.join(commands)} in your WSL terminal",
                    }}, status_code=403)
            if refused in (_APP_UNVERIFIED, peer.CALLER_UNREAD):
                return JSONResponse({"error": {
                    "code": _APP_UNVERIFIED,
                    "message": "brindle couldn't confirm this request came from the brindle app. Restart brindle, "
                               "or run brindle privacy on (or brindle usage-stats on) in your terminal.",
                }}, status_code=403)
            terminal_commands = " and ".join(f"`{command}`" for command in commands)
            return JSONResponse({"error": f"Refused because {refused}. Turn it on in brindle's Settings "
                                          f"or run {terminal_commands} in your own terminal."}, status_code=403)
    # The app sends the policy version it was built with (the notice it
    # shows), never one this daemon told it: the notice counts as seen only
    # for that policy; any other, or none, is refused (409) and nothing is
    # recorded. (A switch change without the notice needs no version: an
    # opt-out always goes through.)
    if "notice_seen" in data and data.get("policy_version") != active_ping.POLICY_VERSION:
        return JSONResponse({**await _status(request), "error": "The privacy policy changed: show the current notice"},
                            status_code=409)
    await run_in_threadpool(_apply, data)
    # status() can wait for the daemon's login-shell read (its opt-outs): off the event loop.
    return JSONResponse(await _status(request))


async def send(request: Request) -> JSONResponse:
    from brindle import active_ping

    data = await _body(request)
    if (not isinstance(data, dict) or set(data) - {"surface", "version", "privacy_only"}
            or data.get("surface", "app") != "app"
            or ("privacy_only" in data and not isinstance(data["privacy_only"], bool))
            or ("version" in data and not isinstance(data["version"], str))):
        return JSONResponse({"error": 'Expected app surface with optional version and boolean privacy_only'},
                            status_code=400)
    refused = await _agent_refusal(request, identified_only=True)
    if refused:
        return JSONResponse({"error": f"refused: {refused}; only the app sends the activity ping"}, status_code=403)
    # Only a report of use learns the staff answer and schedules activity.
    await run_in_threadpool(active_ping.app_trigger, data.get("version"), count_activity=not data.get("privacy_only"))
    return JSONResponse({"ok": True})


async def observe_prompt(request: Request) -> JSONResponse:
    prompt = await _body(request)
    if (not isinstance(prompt, dict) or set(prompt) != {"agent", "pane", "digest", "expires_at"}
            or not all(isinstance(prompt[key], str) for key in ("agent", "pane", "digest"))
            or re.fullmatch(r"[0-9a-f]{64}", prompt["digest"]) is None
            or type(prompt["expires_at"]) not in (int, float)
            or not 0 < prompt["expires_at"] < float("inf")):
        return JSONResponse({"error": "Expected a desktop prompt fingerprint and expiry"}, status_code=400)
    refused = await _agent_refusal(request, identified_only=True)
    if refused:
        return JSONResponse({"error": f"refused: {refused}"}, status_code=403)
    await run_in_threadpool(_note_desktop_prompt, prompt)
    return JSONResponse({"ok": True})


def _note_desktop_prompt(prompt: dict) -> None:
    from brindle import active_ping
    from brindle.db import DB

    db = DB()
    with closing(db.conn):
        active_ping.note_desktop_prompt(db, prompt["agent"], prompt["pane"], prompt["digest"], prompt["expires_at"])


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
    refused = await _agent_refusal(request, identified_only=True)
    if refused:
        return JSONResponse({"error": f"refused: {refused}; only the app records a first-use step"},
                            status_code=403)
    # Recorded once per install, never while the ping is off; sent once the
    # notice is seen (now, or right after it).
    recorded = await run_in_threadpool(_funnel, data["step"])
    return JSONResponse({"recorded": recorded})


ROUTES = [
    Route("/v1/active-ping", get_status, methods=["GET"]),
    Route("/v1/active-ping", update, methods=["POST"]),
    Route("/v1/active-ping/send", send, methods=["POST"]),
    Route("/v1/active-ping/prompt", observe_prompt, methods=["POST"]),
    Route("/v1/active-ping/funnel", funnel, methods=["POST"]),
]
