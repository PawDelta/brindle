"""The app's Media screens, read from and written to the engine's own store.

``GET|PUT /v1/media/switch`` (``{"enabled": bool}``, the setting in
``brindle.media.settings``), ``GET /v1/media/today`` (today's agenda),
``GET /v1/media/sources``, ``PUT /v1/media/sources/{id}/rule`` (``{"rule":
"<the person's words>"}``) and ``GET /v1/media/accounts``. While Media is off
the reads answer empty and open no database.
"""

from __future__ import annotations

import json
from contextlib import closing
from datetime import datetime
from typing import Any

from starlette.routing import Route

from brindle.daemon.routes_actions import _endpoint
from brindle.db import DB
from brindle.media import drafts, rules, settings
from brindle.media.clock import SystemClock
from brindle.media.store import MediaStore
from brindle.media.types import DraftKind, DraftState, Platform, Visibility
from brindle.service.errors import ServiceError

_PLATFORM_GROUP = {"x": "X", "bluesky": "Bluesky", "linkedin": "LinkedIn pages"}
_SOURCE_KINDS = {"github": "github", "rss": "feed", "feed": "feed", "website": "site", "site": "site",
                 "notion": "notion", "mail": "mail", "upload": "upload"}
_NEVER_USED = ["Code", "Secrets", "File paths", "Customer names", "Internal links"]


def get_switch(db: DB, params: dict, body: dict) -> Any:
    return {"enabled": settings.is_enabled(MediaStore())}


def put_switch(db: DB, params: dict, body: dict) -> Any:
    enabled = body.get("enabled")
    if not isinstance(enabled, bool):
        raise ServiceError("invalid", "enabled must be true or false")
    store = MediaStore()
    settings.set_enabled(store, enabled)
    return {"enabled": settings.is_enabled(store)}


def _hhmm(value: str | None) -> str:
    return datetime.fromisoformat(value).strftime("%H:%M") if value else ""


def get_today(db: DB, params: dict, body: dict) -> Any:
    now = SystemClock().now()
    out: dict[str, Any] = {"dateLabel": f"{now:%A} {now.day} {now:%B}", "now": f"{now:%H:%M}",
                           "posts": [], "replies": [], "sentToday": 0, "quietUntil": "", "events": []}
    with closing(MediaStore()) as store:
        if not store.switched_on() or not store.exists():
            return out
        today = now.date().isoformat()
        deliveries: dict[str, list] = {}
        for row in store.conn.execute("SELECT * FROM media_deliveries ORDER BY due_at"):
            deliveries.setdefault(row["draft_id"], []).append(row)
        events = []
        for draft in drafts.list_drafts(store):
            if draft.state is DraftState.SKIPPED:
                continue
            slots = [{"platform": draft.platform.value, "time": _hhmm(d["due_at"])}
                     for d in deliveries.get(draft.id, []) if (d["due_at"] or "").startswith(today)]
            title = draft.text.strip().splitlines()[0][:80] if draft.text.strip() else "Draft"
            if draft.kind in (DraftKind.REPLY, DraftKind.DM):
                if draft.state in (DraftState.AWAITING_APPROVAL, DraftState.YOU_SEND):
                    you = draft.state is DraftState.YOU_SEND
                    out["replies"].append({
                        "id": draft.id, "when": "You send" if you else "Awaiting you", "title": title,
                        "count": 1, "body": draft.text, "platforms": [draft.platform.value]})
                continue
            held = draft.state in (DraftState.AWAITING_APPROVAL, DraftState.EMBARGOED)
            if not slots and not held:
                continue
            post = {"id": draft.id, "title": title, "body": draft.text,
                    "kind": "thread" if draft.kind is DraftKind.THREAD else "text",
                    "slots": slots or [{"platform": draft.platform.value, "time": ""}]}
            if held:
                post["held"] = True
            out["posts"].append(post)
        for row in store.conn.execute(
                "SELECT d.*, x.text AS draft_text FROM media_deliveries d JOIN media_drafts x ON x.id = d.draft_id "
                "WHERE d.due_at LIKE ? OR d.sent_at LIKE ? ORDER BY d.due_at", (today + "%", today + "%")):
            done = row["state"] == "sent"
            out["sentToday"] += int(done and (row["sent_at"] or "").startswith(today))
            if not (row["due_at"] or "").startswith(today):
                continue          # sent today, due another day: counted, not on today's hour scale
            line = (row["text"] or row["draft_text"] or "").strip().splitlines()
            events.append({"id": row["id"], "time": _hhmm(row["due_at"]), "title": line[0][:80] if line else "Post",
                           "slots": [{"platform": Platform(_platform_of(store, row["account_id"])).value, "time": ""}],
                           **({"done": True} if done else {})})
        out["events"] = events
    return out


def _platform_of(store: MediaStore, account_id: str) -> str:
    row = store.conn.execute("SELECT platform FROM media_accounts WHERE id = ?", (account_id,)).fetchone()
    return row["platform"] if row else Platform.X.value


def get_sources(db: DB, params: dict, body: dict) -> Any:
    out: dict[str, Any] = {"sources": [], "suggestions": list(rules.PRESETS.values()), "neverUsed": _NEVER_USED}
    with closing(MediaStore()) as store:
        if not store.switched_on() or not store.exists():
            return out
        for row in store.conn.execute("SELECT * FROM media_sources ORDER BY created_at, id"):
            visibility = Visibility(row["visibility"])
            rule = _stored_rule(row["rule_json"]) or rules.default_rule(visibility).text
            count = store.conn.execute("SELECT COUNT(*) FROM media_source_items WHERE source_id = ?",
                                       (row["id"],)).fetchone()[0]
            out["sources"].append({
                "id": row["id"], "name": row["name"], "kind": _SOURCE_KINDS.get(row["kind"], "upload"),
                "detail": f"{count} item{'s' if count != 1 else ''} read" + (", paused" if row["paused"] else ""),
                "visibility": visibility.value, "rule": rule})
    return out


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
        for row in store.conn.execute("SELECT * FROM media_accounts ORDER BY created_at, id"):
            out.append({
                "id": row["id"], "platform": row["platform"],
                "group": _PLATFORM_GROUP.get(row["platform"], row["platform"]),
                "name": row["handle"], "handle": row["handle"], "state": "connected",
                "settings": [
                    {"label": "Posts", "value": "Paused" if row["paused"] else "After your OK"},
                    {"label": "Publishing", "value": "Dry run" if row["dry_run"] else "Live"}]})
    return {"accounts": out}


ROUTES = [
    Route("/v1/media/switch", _endpoint(get_switch), methods=["GET"]),
    Route("/v1/media/switch", _endpoint(put_switch), methods=["PUT"]),
    Route("/v1/media/today", _endpoint(get_today), methods=["GET"]),
    Route("/v1/media/sources", _endpoint(get_sources), methods=["GET"]),
    Route("/v1/media/sources/{id}/rule", _endpoint(put_source_rule), methods=["PUT"]),
    Route("/v1/media/accounts", _endpoint(get_accounts), methods=["GET"]),
]
