"""Engine-backed projections and decisions for Media's outreach tabs."""

from __future__ import annotations

import json
from datetime import datetime, timedelta
from sqlite3 import Row
from urllib.parse import urlsplit

from brindle.media import drafts, queue, voice
from brindle.media.adapters import handoff
from brindle.media.batch import DraftConflict
from brindle.media.clock import Clock
from brindle.media.store import MediaStore
from brindle.media.types import DraftState, Handoff


class OutreachNotFound(LookupError):
    """The requested target, rule or offer is missing."""


_HANDOFF_HOSTS = {
    "x": {"x.com", "www.x.com", "twitter.com", "www.twitter.com"},
    "bluesky": {"bsky.app"},
    "linkedin": {"linkedin.com", "www.linkedin.com"},
}


def _readable(store: MediaStore) -> bool:
    return store.switched_on() and store.exists()


def _when(value: str, now: datetime) -> str:
    stamp = datetime.fromisoformat(value).astimezone()
    return stamp.strftime("%H:%M" if stamp.date() == now.astimezone().date() else "%b %d")


def _target_draft(store: MediaStore, target: Row) -> Row | None:
    return store.conn.execute(
        "SELECT * FROM media_drafts WHERE id = ? AND account_id = ? AND platform = ? "
        "AND kind IN ('reply', 'dm')",
        (target["draft_id"], target["account_id"], target["platform"]),
    ).fetchone()


def _handoff_url(value: object, platform: str) -> str | None:
    if isinstance(value, str):
        try:
            url = urlsplit(value)
            if url.scheme == "https" and url.netloc.lower() in _HANDOFF_HOSTS[platform] and "\\" not in value:
                return value
        except ValueError:
            pass
    return None


def _pacing(store: MediaStore, now: datetime) -> list[dict]:
    rows = store.conn.execute(
        "SELECT a.id, a.platform, a.handle, a.paused, ("
        "SELECT q.due_at FROM media_deliveries q JOIN media_drafts d ON d.id = q.draft_id "
        "WHERE q.account_id = a.id AND q.kind IN ('reply', 'dm') AND q.state IN ('scheduled', 'deferred') "
        "AND d.state = 'scheduled' AND d.revision = q.revision "
        "ORDER BY julianday(q.due_at) LIMIT 1"
        ") AS next_due FROM media_accounts a ORDER BY a.created_at, a.id"
    )
    pacing = []
    for row in rows:
        pace = {"platform": row["platform"], "handle": row["handle"],
                "left": "Account paused" if row["paused"] else "Cold outreach · You send"}
        if row["next_due"] and not row["paused"]:
            pace["next"] = _when(row["next_due"], now)
        pacing.append(pace)
    return pacing


def outreach_data(store: MediaStore, clock: Clock) -> dict:
    data = {key: [] for key in ("replies", "searches", "leads", "prospects", "pacing", "setAside", "closed")}
    if not _readable(store):
        return data
    now = clock.now()
    week_start = now.date() - timedelta(days=now.weekday())
    conn = store.conn
    data["pacing"] = _pacing(store, now)
    data["searches"] = [
        {"id": row["id"], "text": row["text"], "platforms": json.loads(row["platforms_json"])}
        for row in conn.execute("SELECT * FROM media_outreach_searches ORDER BY id")
    ]
    for target in conn.execute(
        "SELECT t.*, a.platform, a.handle AS account_handle FROM media_outreach_targets t "
        "JOIN media_accounts a ON a.id = t.account_id ORDER BY t.discovered_at DESC, t.id"
    ):
        channels = json.loads(target["channels_json"])
        details = json.loads(target["details_json"])
        row = _target_draft(store, target)
        draft = drafts.from_row(row) if row is not None else None
        who = {"name": details.get("name", target["handle"]), "handle": target["handle"], "platform": target["platform"]}
        if "tone" in details:
            who["tone"] = details["tone"]
        state = draft.state if draft else None
        disposition = target["disposition"]
        if state is DraftState.AWAITING_APPROVAL and disposition == "approved":
            disposition = None  # The queue's resume flow can ask for approval again.
        if disposition or state in (DraftState.SKIPPED, DraftState.SENT):
            note = "Skipped" if disposition == "skipped" or state is DraftState.SKIPPED else "Sent"
            if disposition == "approved" and state not in (DraftState.SENT, DraftState.SKIPPED):
                note = "Approved"
            resolved_at = target["resolved_at"] or (row and row["updated_at"]) or target["discovered_at"]
            past = {
                "id": target["id"], "who": who, "line": target["text"], "note": note,
                "when": _when(resolved_at, now),
            }
            if "listening" in channels and note == "Skipped":
                data["setAside"].append(past)
            if "outreach" in channels and datetime.fromisoformat(resolved_at).date() >= week_start:
                data["closed"].append(past)
            continue
        if state in (DraftState.APPROVED, DraftState.SCHEDULED):
            continue

        item = {
            "id": target["id"], "target": target["id"], "who": who, "post": target["text"],
            "when": _when(target["discovered_at"], now),
        }
        if "counts" in details:
            item["counts"] = details["counts"]
        if draft and state in (DraftState.AWAITING_APPROVAL, DraftState.YOU_SEND):
            item["draft"] = {
                "text": draft.text, "channel": draft.kind.value, "revision": draft.revision,
                "youSend": handoff(draft) is Handoff.YOU_SEND, "accountHandle": target["account_handle"],
            }
            if url := _handoff_url(details.get("url"), target["platform"]):
                item["draft"]["url"] = url
        elif draft and draft.reasons:
            item["held"] = " ".join(draft.reasons)
        elif details.get("held"):
            item["held"] = details["held"]

        why = details.get("why", "Mentioned you")
        cold = not bool(row["warm"]) if row else "replies" not in channels
        if "replies" in channels and "draft" in item:
            data["replies"].append({**item, "why": why})
        if "listening" in channels:
            data["leads"].append({
                **item, "found": details.get("found", why if "replies" in channels else "Found by listening"),
                "cold": cold, "signals": details.get("signals", []),
            })
        if "outreach" in channels:
            data["prospects"].append({
                **item, "cold": cold, "note": details.get("note", target["text"]),
                "state": details.get("state", "found"), "waiting": details.get("waiting", False),
            })
    return data


def _require_enabled(store: MediaStore) -> None:
    if not store.switched_on():
        raise DraftConflict("Media is off.")


def outreach_decide(store: MediaStore, target_id: str, body: dict, clock: Clock) -> dict:
    _require_enabled(store)
    action = body.get("action")
    if action not in ("approve", "edit", "skip", "sent"):
        raise ValueError("Choose approve, edit, skip or sent.")
    revision = body.get("revision")
    if (revision is not None or action != "skip") and (type(revision) is not int or revision < 1):
        raise ValueError("A draft revision must be a positive integer.")
    with store.transaction() as conn:
        _require_enabled(store)
        target = conn.execute(
            "SELECT t.*, a.platform FROM media_outreach_targets t JOIN media_accounts a ON a.id = t.account_id "
            "WHERE t.id = ?", (target_id,),
        ).fetchone()
        if target is None:
            raise OutreachNotFound("No such outreach target.")
        row = _target_draft(store, target)
        if target["draft_id"] is not None and row is None:
            raise DraftConflict("The draft does not match this target.")
        disposition = target["disposition"]
        if disposition in ("skipped", "sent") or (
            disposition == "approved" and (row is None or row["state"] != DraftState.AWAITING_APPROVAL.value)
        ):
            raise DraftConflict("This target has already been resolved.")
        if row is None and (action != "skip" or revision is not None):
            raise DraftConflict("This target has no draft.")
        now = clock.now()
        disposition = {"approve": "approved", "edit": "approved", "skip": "skipped", "sent": "sent"}[action]
        if row is not None:
            disposition = _decide_draft(store, row, action, revision, body, now)
        conn.execute(
            "UPDATE media_outreach_targets SET disposition = ?, resolved_at = ? WHERE id = ?",
            (disposition, now.isoformat() if disposition else None, target_id),
        )
    return outreach_data(store, clock)


def _decide_draft(store: MediaStore, row: Row, action: str, revision: int | None,
                  body: dict, now: datetime) -> str | None:
    draft = drafts.from_row(row)
    if revision != draft.revision:
        raise DraftConflict("This draft has changed. Open the latest version.")
    allowed = (DraftState.AWAITING_APPROVAL, DraftState.YOU_SEND)
    if draft.state not in allowed and not (action == "skip" and draft.state is DraftState.EMBARGOED):
        raise DraftConflict("This draft is no longer waiting for a decision.")
    manual = handoff(draft) is Handoff.YOU_SEND
    if action == "sent" and not manual:
        raise DraftConflict("Only a handoff can be marked sent.")

    text = body.get("text", draft.text) if action == "sent" else draft.text
    if action == "edit":
        text = body.get("text")
    saved = action == "edit" and text != draft.text
    if action != "skip":
        if not isinstance(text, str) or not drafts.fits_platform(text, draft.platform):
            raise ValueError("The draft is empty or exceeds the platform length limit.")
        if not manual and not draft.target:
            raise DraftConflict("This draft has no platform destination.")
        if draft.source_item_ids and action != "sent":
            problems = drafts.review(text, draft.platform, voice.load(store), drafts.draft_evidence(store, draft, now),
                                     own=draft.own or saved)
            if problems:
                raise DraftConflict(" ".join(problems))

    state = {"approve": DraftState.APPROVED, "edit": DraftState.APPROVED,
             "skip": DraftState.SKIPPED, "sent": DraftState.SENT}[action]
    if state is DraftState.APPROVED and manual:
        state = DraftState.YOU_SEND
    store.conn.execute(
        "UPDATE media_drafts SET text = ?, revision = ?, content_hash = ?, state = ?, updated_at = ? WHERE id = ?",
        (text, draft.revision + (text != draft.text), drafts.content_hash(text), state.value, now.isoformat(), draft.id),
    )
    if saved:
        store.conn.execute("UPDATE media_drafts SET person_hash = content_hash WHERE id = ?", (draft.id,))
    if action in ("approve", "edit"):
        drafts.record_approval(store, draft.id, draft.revision + (text != draft.text), text)
    if state is DraftState.APPROVED:
        _require_enabled(store)
        delivery = queue.enqueue(store, draft.id, now)
        return "approved" if delivery else "skipped"
    if state is DraftState.YOU_SEND:
        return None
    return state.value


def automation_data(store: MediaStore) -> dict:
    data = {"accounts": [], "rules": [], "offers": []}
    if not _readable(store):
        return data
    data["accounts"] = [
        {"id": row["id"], "platform": row["platform"], "name": row["handle"]}
        for row in store.conn.execute("SELECT * FROM media_accounts ORDER BY created_at, id")
    ]
    data["rules"] = [
        {**json.loads(row["rule_json"]), "id": row["id"], "account": row["account_id"], "state": row["state"]}
        for row in store.conn.execute("SELECT * FROM media_automation_rules ORDER BY id")
    ]
    data["offers"] = pending_offers(store)
    return data


def pending_offers(store: MediaStore) -> list[dict]:
    if not _readable(store):
        return []
    return [
        {**json.loads(row["offer_json"]), "id": row["id"], "platform": row["platform"], "handle": row["handle"]}
        for row in store.conn.execute(
            "SELECT o.*, a.platform, a.handle FROM media_automation_offers o "
            "JOIN media_accounts a ON a.id = o.account_id WHERE o.decision IS NULL ORDER BY o.id"
        )
    ]


def automation_set_rule(store: MediaStore, rule_id: str, body: dict) -> dict:
    _require_enabled(store)
    enabled = body.get("enabled")
    if not isinstance(enabled, bool):
        raise ValueError("Enabled must be true or false.")
    with store.transaction() as conn:
        _require_enabled(store)
        changed = conn.execute(
            "UPDATE media_automation_rules SET state = ? WHERE id = ?", ("on" if enabled else "off", rule_id),
        )
        if not changed.rowcount:
            raise OutreachNotFound("No such automation rule.")
    return automation_data(store)


def automation_decide_offer(store: MediaStore, offer_id: str, body: dict, clock: Clock) -> dict:
    _require_enabled(store)
    decision = body.get("decision")
    if decision not in ("accepted", "declined"):
        raise ValueError("Choose accepted or declined.")
    with store.transaction() as conn:
        _require_enabled(store)
        row = conn.execute("SELECT * FROM media_automation_offers WHERE id = ?", (offer_id,)).fetchone()
        if row is None:
            raise OutreachNotFound("No such automation offer.")
        if row["decision"] is None:
            if decision == "accepted":
                offer = json.loads(row["offer_json"])
                rule = {"group": offer["rule_group"], "name": offer["rule_name"],
                        "applies": offer["rule_applies"], "week": None}
                conn.execute(
                    "INSERT INTO media_automation_rules (id, account_id, state, rule_json) VALUES (?, ?, 'on', ?)",
                    (f"offer:{offer_id}", row["account_id"], json.dumps(rule)),
                )
            conn.execute("UPDATE media_automation_offers SET decision = ?, decided_at = ? WHERE id = ?",
                         (decision, clock.now().isoformat(), offer_id))
        elif row["decision"] != decision:
            raise DraftConflict("This offer was already answered.")
    return automation_data(store)
