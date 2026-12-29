"""The app's Media screens, read from and written to the engine's own store.

``GET /v1/media/switch`` returns ``{"enabled": bool, "available": bool}``.
``PUT /v1/media/switch`` takes ``{"enabled": bool}``.
``GET|POST|DELETE /v1/media/server/session`` answer ``{"available": bool,
"connected": bool, "store": str, "enabled": bool | null}``: the store Media uses
and that store's own switch, null when the store can't say. The POST's optional
``enable`` turns Media on for the team it connects.
``GET /v1/media/today`` (today's agenda),
``GET|POST /v1/media/sources``, ``PUT /v1/media/sources/{id}/rule`` (``{"rule":
"<the person's words>"}``) and ``GET /v1/media/accounts``. For staff who turn
Media off, the reads answer empty and open no Media database.

The release link at ``/v1/media/release-link`` uses its own settings and state.

Set up, Pause and Team (``brindle.media.onboarding``): ``GET|PUT
/v1/media/setup``, ``GET|PUT /v1/media/accounts/{id}/pause``, ``GET
/v1/media/team``, ``PUT /v1/media/team/{id}/role``, ``POST
/v1/media/team/invites`` and ``PUT /v1/media/team/coverage``.
"""

from __future__ import annotations

import json
import sqlite3
from contextlib import closing
from datetime import datetime
from typing import Any

from starlette.background import BackgroundTask
from starlette.responses import JSONResponse
from starlette.routing import Route

from brindle import bus
from brindle.daemon.routes_actions import _endpoint
from brindle.daemon.routes_media_calendar import ROUTES as CALENDAR_ROUTES
from brindle.daemon.routes_media_composer import ROUTES as COMPOSER_ROUTES
from brindle.daemon.routes_media_email import ROUTES as EMAIL_ROUTES
from brindle.daemon.routes_media_insights import ROUTES as INSIGHTS_ROUTES
from brindle.daemon.routes_media_launch import ROUTES as LAUNCH_ROUTES
from brindle.daemon.routes_media_missed import ROUTES as MISSED_ROUTES
from brindle.daemon.routes_media_outreach import ROUTES as OUTREACH_ROUTES
from brindle.daemon.routes_media_review import ROUTES as REVIEW_ROUTES
from brindle.daemon.routes_media_support import publish_drafts_changed, with_media_server
from brindle.db import DB
from brindle.media import (
    calendar, drafts, entry, hosted, made_launches, onboarding, queue, release_link, rules, server_client, settings,
)
from brindle.media.clock import SystemClock
from brindle.media.results import post_url
from brindle.media.store import MediaStore
from brindle.media.types import DraftKind, DraftState, Platform, Visibility
from brindle.service.errors import ServiceError

_PLATFORM_GROUP = {"x": "X", "bluesky": "Bluesky", "linkedin": "LinkedIn pages", "instagram": "Instagram",
                   "facebook": "Facebook pages", "youtube": "YouTube", "tiktok": "TikTok"}
_SOURCE_KINDS = {"github": "github", "rss": "feed", "feed": "feed", "website": "site", "site": "site",
                 "notion": "notion", "mail": "mail", "upload": "upload"}
_NEVER_USED = ["Code", "Secrets", "File paths", "Customer names", "Internal links"]


def get_switch(db: DB, params: dict, body: dict) -> Any:
    available = settings.is_available()
    enabled = available and settings.is_enabled(MediaStore())
    return {"enabled": enabled, "available": available}


def put_switch(db: DB, params: dict, body: dict) -> Any:
    enabled = body.get("enabled")
    if not isinstance(enabled, bool):
        raise ServiceError("invalid", "enabled must be true or false")
    store = MediaStore()
    previous = settings.is_enabled(store)
    settings.set_enabled(store, enabled)
    current = settings.is_enabled(store)
    if current != previous:
        bus.publish(db, "inbox.changed")
    return {"enabled": current}


def get_release_link(db: DB, params: dict, body: dict) -> Any:
    return release_link.status()


def put_release_link(db: DB, params: dict, body: dict) -> Any:
    return release_link.connect(body.get("key"), body.get("baseUrl"))


def delete_release_link(db: DB, params: dict, body: dict) -> Any:
    return release_link.disconnect()


def put_release_link_repos(db: DB, params: dict, body: dict) -> Any:
    return release_link.set_repos(body.get("repos"))


def dismiss_release_link_failure(db: DB, params: dict, body: dict) -> Any:
    return release_link.dismiss_failure(body.get("failure"))


def get_server_session(db: DB, params: dict, body: dict) -> Any:
    return server_client.current()


def exchange_server_session(db: DB, params: dict, body: dict) -> Any:
    code, verifier, enable = body.get("code"), body.get("code_verifier"), body.get("enable")
    if not isinstance(code, str) or not isinstance(verifier, str) or not isinstance(enable, bool | None):
        raise ServiceError("invalid", "The Media sign-in response is invalid.")
    saved = server_client.exchange_session(code, verifier, enable)
    return {**server_client.current(), "saved": saved}      # another sign-in may have replaced it by now


def delete_server_session(db: DB, params: dict, body: dict) -> Any:
    server_client.disconnect()
    return server_client.current()


def start_connect(db: DB, params: dict, body: dict) -> Any:
    try:
        platform = Platform(params["platform"])
    except ValueError:
        raise ServiceError("platform_unavailable", "This network can't be connected yet.", 404) from None
    with hosted.connect_client(params.get(server_client.STORE_PARAM)) as client:
        return JSONResponse(client.start_connect(platform), headers={"Cache-Control": "no-store"})


def finish_connect(db: DB, params: dict, body: dict) -> Any:
    with hosted.connect_client() as client:
        return hosted.complete_connect(client, body)


def get_connected_accounts(db: DB, params: dict, body: dict) -> Any:
    try:
        with hosted.connect_client() as client:
            return {"accounts": client.connect_accounts()}
    except ServiceError as error:
        if error.code != "signed_out":
            raise
        return {"accounts": []}


def _local(value: str | None) -> datetime | None:
    """A stored time on this machine's clock, which is the one the person reads."""
    return datetime.fromisoformat(value).astimezone() if value else None


def _hhmm(value: str | None) -> str:
    at = _local(value)
    return at.strftime("%H:%M") if at else ""


def get_today(db: DB, params: dict, body: dict) -> Any:
    now = SystemClock().now().astimezone()
    out: dict[str, Any] = {"dateLabel": f"{now:%A} {now.day} {now:%B}", "now": f"{now:%H:%M}",
                           "posts": [], "replies": [], "sentToday": 0, "quietUntil": "", "events": [],
                           "drafting": False, "issues": []}
    with closing(MediaStore()) as store:
        if not store.switched_on() or not store.exists():
            return out
        out["drafting"] = store.read_setting("setup_drafting") == "1"
        if store.read_setting(entry.DRAFTING_FAILURE) == "1":
            out["issues"].append({"kind": "drafting"})
        for account in store.conn.execute(
            """SELECT a.id, a.handle, a.platform, a.disconnected FROM media_accounts a
               LEFT JOIN media_pauses p ON p.account_id = a.id
               WHERE (a.paused = 1 AND p.kind = 'sign-in' AND a.disconnected = 0)
                  OR (a.disconnected = 1 AND NOT EXISTS (
                      SELECT 1 FROM media_accounts replacement
                      WHERE replacement.platform = a.platform AND lower(replacement.handle) = lower(a.handle)
                        AND (replacement.disconnected = 0 OR replacement.rowid > a.rowid)))
               ORDER BY a.created_at, a.id"""
        ):
            out["issues"].append({"kind": "account", "accountId": account["id"], "handle": account["handle"],
                                  "platform": account["platform"], "disconnected": bool(account["disconnected"])})
        today = now.date()

        def is_today(value: str | None) -> bool:
            return value is not None and _local(value).date() == today

        deliveries: dict[str, list] = {}
        needs_attention = queue.deliveries_needing_attention(store, now)
        delivery_rows = store.conn.execute(
            "SELECT d.*, x.text AS draft_text, COALESCE(a.platform, 'x') AS platform FROM media_deliveries d "
            "JOIN media_drafts x ON x.id = d.draft_id LEFT JOIN media_accounts a ON a.id = d.account_id "
            "ORDER BY d.due_at"
        ).fetchall()
        for row in delivery_rows:
            deliveries.setdefault(row["draft_id"], []).append(row)

        def live(row) -> str | None:
            return post_url(row["permalink"], row["dry_run"]) if row["state"] == "sent" else None

        events = []
        for draft in drafts.list_drafts(store):
            if draft.state is DraftState.SKIPPED:
                continue
            # what has gone out shows when it went, as the Calendar and Results do
            slots = [{"platform": draft.platform.value, "time": _hhmm(at)}
                     for d in deliveries.get(draft.id, []) if d["id"] not in needs_attention
                     and d["state"] != "cancelled"
                     and is_today(at := d["sent_at"] or d["due_at"])]
            title = draft.text.strip().splitlines()[0][:80] if draft.text.strip() else "Draft"
            if draft.kind in (DraftKind.REPLY, DraftKind.DM):
                if draft.state in (DraftState.AWAITING_APPROVAL, DraftState.YOU_SEND):
                    you = draft.state is DraftState.YOU_SEND
                    out["replies"].append({
                        "id": draft.id, "when": "You send" if you else "Awaiting you", "title": title,
                        "count": 1, "body": draft.text, "platforms": [draft.platform.value]})
                continue
            held = draft.state in (DraftState.AWAITING_APPROVAL, DraftState.EMBARGOED, DraftState.HELD)
            if not slots and not held:
                continue
            post = {"id": draft.id, "title": title, "body": draft.text,
                    "kind": "thread" if draft.kind is DraftKind.THREAD else "text",
                    "slots": slots or [{"platform": draft.platform.value, "time": ""}]}
            if held:
                post["held"] = True
            elif draft.state is DraftState.SENT:
                outcomes = (calendar.send_outcome(d["state"], d["dry_run"]) for d in deliveries.get(draft.id, []))
                projection = "previewed" if calendar.previewed_only(outcomes) else "sent"
                post[projection] = True
                if url := next((u for d in deliveries.get(draft.id, []) if (u := live(d))), None):
                    post["url"] = url
            elif draft.state is DraftState.SCHEDULED:
                post["scheduled"] = True
            out["posts"].append(post)
        for row in delivery_rows:
            previewed = row["state"] == "sent" and row["dry_run"]
            done = row["state"] == "sent" and not previewed
            out["sentToday"] += int(done and is_today(row["sent_at"]))
            line = (row["text"] or row["draft_text"] or "").strip().splitlines()
            title = line[0][:80] if line else "Post"
            if row["id"] in needs_attention:
                out["issues"].append({"kind": "delivery", "deliveryId": row["id"], "title": title,
                                      "platform": row["platform"], "uncertain": row["state"] == "reconcile_required"})
                continue
            if row["state"] == "cancelled":          # it won't go out: nothing to show as coming
                continue
            at = row["sent_at"] or row["due_at"]     # what has gone out is on the day, and at the time, it went
            if not is_today(at):
                continue
            events.append({"id": row["id"], "postId": row["draft_id"], "time": _hhmm(at),
                           "title": title, "slots": [{"platform": row["platform"], "time": ""}],
                           **({"done": True} if done else {}),
                           **({"previewed": True} if previewed else {}),
                           **({"url": url} if (url := live(row)) else {})})
        out["events"] = events
        out["launchOffers"] = made_launches.offers(store, now)
    return out


def post_draft_pass(db: DB, params: dict, body: dict) -> Any:
    with closing(MediaStore()) as store:
        if entry.rerun_drafts(store, SystemClock()):
            publish_drafts_changed()
    return {"ok": True}


def get_sources(db: DB, params: dict, body: dict) -> Any:
    out: dict[str, Any] = {"sources": [], "suggestions": list(rules.PRESETS.values()), "neverUsed": _NEVER_USED}
    with closing(MediaStore()) as store:
        if not store.switched_on() or not store.exists():
            return out
        out["sources"] = [_source_data(store, row) for row in store.conn.execute(
            "SELECT * FROM media_sources ORDER BY created_at, id")]
    return out


def _source_data(store: MediaStore, row: sqlite3.Row) -> dict[str, Any]:
    visibility = Visibility(row["visibility"])
    rule = _stored_rule(row["rule_json"]) or rules.default_rule(visibility).text
    count = store.conn.execute("SELECT COUNT(*) FROM media_source_items WHERE source_id = ?",
                               (row["id"],)).fetchone()[0]
    return {"id": row["id"], "name": row["name"], "kind": _SOURCE_KINDS.get(row["kind"], "upload"),
            "detail": f"{count} item{'s' if count != 1 else ''} read" + (", paused" if row["paused"] else ""),
            "visibility": visibility.value, "rule": rule}


def post_source(db: DB, params: dict, body: dict) -> Any:
    with closing(MediaStore()) as store:
        return _source_data(store, onboarding.add_source(store, body, SystemClock()))


def _stored_rule(raw: str | None) -> str | None:
    try:
        return json.loads(raw)["text"] if raw else None
    except (ValueError, KeyError, TypeError):
        return None


def _rule_json(rule: rules.QuoteRule) -> str:
    return json.dumps({
        "text": rule.text, "mode": rule.mode.value,
        "unlock": ({"kind": rule.unlock.kind.value, "ref": rule.unlock.ref, "source_id": rule.unlock.source_id}
                   if rule.unlock else None),
        "exclusions": sorted(e.value for e in rule.exclusions),
        "include": list(rule.include), "exclude": list(rule.exclude)})


def put_source_rule(db: DB, params: dict, body: dict) -> Any:
    text = body.get("rule")
    if not isinstance(text, str) or not text.strip():
        raise ServiceError("invalid", "rule must be the rule in words")
    with closing(MediaStore()) as store:
        if not store.switched_on():
            raise ServiceError("conflict", "Media is off", 409)
        was = body.get("was")
        if was is not None and not isinstance(was, str):
            raise ServiceError("invalid", "was must be the rule as last read")
        conn = store.conn
        conn.execute("BEGIN IMMEDIATE")      # read, compare and write as one step: two windows can't both pass the check
        try:
            stored = conn.execute("SELECT rule_json, visibility FROM media_sources WHERE id = ?",
                                  (params["id"],)).fetchone()
            if stored is None:
                raise ServiceError("not_found", "no such source", 404)
            current = _stored_rule(stored["rule_json"]) or rules.default_rule(Visibility(stored["visibility"])).text
            if was is not None and was != current:
                # The screen's copy is older than the engine's: never overwrite a newer rule.
                raise ServiceError("conflict", "the rule changed since it was read", 409)
            if text.strip() == current:
                result = current      # untouched: keep the stored reading as it is
            else:
                rule = rules.parse_rule(text.strip())
                conn.execute("UPDATE media_sources SET rule_json = ? WHERE id = ?", (_rule_json(rule), params["id"]))
                result = rule.text
            conn.execute("COMMIT")
        except BaseException:
            conn.execute("ROLLBACK")
            raise
        return {"id": params["id"], "rule": result}


def get_accounts(db: DB, params: dict, body: dict) -> Any:
    out: list[dict] = []
    with closing(MediaStore()) as store:
        if not store.switched_on() or not store.exists():
            return {"accounts": out}
        for row in store.conn.execute("SELECT * FROM media_accounts WHERE disconnected = 0 ORDER BY created_at, id"):
            out.append({
                "id": row["id"], "platform": row["platform"],
                "group": _PLATFORM_GROUP.get(row["platform"], row["platform"]),
                "name": row["handle"], "handle": row["handle"],
                "state": "paused" if row["paused"] else "connected",
                "settings": [
                    {"label": "Posts", "value": "Paused" if row["paused"] else "After your OK"},
                    {"label": "Publishing", "value": "Dry run" if row["dry_run"] else "Live"}]})
    return {"accounts": out}


def _off_reads(store: MediaStore) -> bool:
    return not store.switched_on() or not store.exists()


def get_setup(db: DB, params: dict, body: dict) -> Any:
    with closing(MediaStore()) as store:
        return onboarding.saved_setup(store)


def put_setup(db: DB, params: dict, body: dict) -> Any:
    from brindle.daemon.lifecycle import _media_sweep

    with closing(MediaStore()) as store:
        result = onboarding.save_setup(store, body, SystemClock(), start_drafting=True)
        if store.read_setting("setup_drafting") == "1":
            return JSONResponse(result, background=BackgroundTask(_media_sweep, first_setup=True))
        return result


def get_pause(db: DB, params: dict, body: dict) -> Any:
    with closing(MediaStore()) as store:
        if _off_reads(store):
            raise ServiceError("not_found", "no such account", 404)
        return onboarding.pause_info(store, params["id"], SystemClock())


def put_pause(db: DB, params: dict, body: dict) -> Any:
    with closing(MediaStore()) as store:
        return onboarding.set_pause(store, params["id"], body, SystemClock())


def delete_account(db: DB, params: dict, body: dict) -> Any:
    with closing(MediaStore()) as store:
        return onboarding.disconnect(store, params["id"], SystemClock())


def get_team(db: DB, params: dict, body: dict) -> Any:
    with closing(MediaStore()) as store:
        return onboarding.team(store)


def put_person_role(db: DB, params: dict, body: dict) -> Any:
    with closing(MediaStore()) as store:
        return onboarding.set_role(store, params["id"], body)


def post_invite(db: DB, params: dict, body: dict) -> Any:
    with closing(MediaStore()) as store:
        return onboarding.invite(store, body, SystemClock())


def put_coverage(db: DB, params: dict, body: dict) -> Any:
    with closing(MediaStore()) as store:
        return onboarding.save_coverage(store, body, SystemClock())


ROUTES = [
    Route("/v1/media/setup", _endpoint(get_setup), methods=["GET"]),
    Route("/v1/media/setup", _endpoint(put_setup), methods=["PUT"]),
    Route("/v1/media/accounts/{id}/pause", _endpoint(get_pause), methods=["GET"]),
    Route("/v1/media/accounts/{id}/pause", _endpoint(put_pause), methods=["PUT"]),
    Route("/v1/media/accounts/{id}", _endpoint(delete_account), methods=["DELETE"]),
    Route("/v1/media/team", _endpoint(get_team), methods=["GET"]),
    Route("/v1/media/team/{id}/role", _endpoint(put_person_role), methods=["PUT"]),
    Route("/v1/media/team/invites", _endpoint(post_invite), methods=["POST"]),
    Route("/v1/media/team/coverage", _endpoint(put_coverage), methods=["PUT"]),
    Route("/v1/media/switch", _endpoint(get_switch), methods=["GET"]),
    Route("/v1/media/switch", _endpoint(put_switch), methods=["PUT"]),
    Route("/v1/media/release-link", _endpoint(get_release_link), methods=["GET"]),
    Route("/v1/media/release-link", _endpoint(put_release_link, body_limit=lambda: 8192), methods=["PUT"]),
    Route("/v1/media/release-link", _endpoint(delete_release_link), methods=["DELETE"]),
    Route("/v1/media/release-link/repos", _endpoint(put_release_link_repos, body_limit=lambda: 8192), methods=["PUT"]),
    Route("/v1/media/release-link/dismiss", _endpoint(dismiss_release_link_failure), methods=["POST"]),
    Route("/v1/media/server/session", _endpoint(get_server_session), methods=["GET"]),
    Route("/v1/media/server/session", _endpoint(exchange_server_session, body_limit=lambda: 8192), methods=["POST"]),
    Route("/v1/media/server/session", _endpoint(delete_server_session), methods=["DELETE"]),
    Route("/v1/media/connect/accounts", _endpoint(get_connected_accounts), methods=["GET"]),
    Route("/v1/media/connect/finish", _endpoint(finish_connect, body_limit=lambda: 8192), methods=["POST"]),
    Route("/v1/media/connect/{platform}", _endpoint(start_connect), methods=["POST"]),
    Route("/v1/media/today", _endpoint(get_today), methods=["GET"]),
    Route("/v1/media/today/draft", _endpoint(post_draft_pass), methods=["POST"]),
    Route("/v1/media/sources", _endpoint(get_sources), methods=["GET"]),
    Route("/v1/media/sources", _endpoint(post_source), methods=["POST"]),
    Route("/v1/media/sources/{id}/rule", _endpoint(put_source_rule), methods=["PUT"]),
    Route("/v1/media/accounts", _endpoint(get_accounts), methods=["GET"]),
    *REVIEW_ROUTES,
    *CALENDAR_ROUTES,
    *COMPOSER_ROUTES,
    *OUTREACH_ROUTES,
    *LAUNCH_ROUTES,
    *INSIGHTS_ROUTES,
    *MISSED_ROUTES,
    *EMAIL_ROUTES,
]

ROUTES = [with_media_server(route) for route in ROUTES]
