"""What the app's Set up, Pause and Team screens keep in Media's store.

Set up saves everything it collected (accounts, sources, voice, the phrases to
never say, the approval preference) in one transaction and marks onboarding
done last, so a half-saved setup is never "done". Pause is the account's own
``paused`` flag, which the queue already skips, plus the reason it was paused.
Team is the people, their roles, who covers a launch while its owner is away,
and pending invites (no mail is sent for one).
"""

from __future__ import annotations

import getpass
import json
import re
import sqlite3
from dataclasses import replace
from datetime import datetime, timedelta
from typing import Any
from urllib.parse import urlsplit

from brindle.media import hosted, settings
from brindle.media import voice as voices
from brindle.media.clock import Clock
from brindle.media.queue import PILOT, _set_draft_state
from brindle.media.sources.github import valid_repo
from brindle.media.sources.website import public_web_url
from brindle.media.store import MediaStore
from brindle.media.types import DraftState, Platform
from brindle.service.errors import ServiceError

VOICES = ("Plain", "Warm", "Technical")
ROLES = ("Owner", "Approver", "Outreach", "Viewer")
APPROVERS = ("Owner", "Approver")           # the roles that may approve a launch's private posts
_SOURCE_KINDS = {"site": "website", "website": "website", "github": "github", "feed": "rss", "rss": "rss"}
_SOURCE_LIMIT = 50
_CHOICES = ("approver", "phone", "hold")
_HELD = ("scheduled", "deferred")
_EMAIL = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
JOBS = [
    {"id": "j1", "label": "Public posts and replies", "needs": "posts"},
    {"id": "j2", "label": "Handoffs and conversations", "needs": "handoffs"},
    {"id": "j3", "label": "Posts from private sources", "needs": "private"},
]


def _invalid(message: str) -> ServiceError:
    return ServiceError("invalid", message)


def slug(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")


def _text(value: Any, what: str, *, limit: int = 300) -> str:
    if not isinstance(value, str) or not value.strip() or len(value) > limit:
        raise _invalid(f"{what} must be text")
    return value.strip()


def _texts(value: Any, what: str) -> list[str]:
    if not isinstance(value, list) or len(value) > 200:
        raise _invalid(f"{what} must be a list")
    return [_text(v, what, limit=1000) for v in value]


def _live(store: MediaStore) -> bool:
    return store.switched_on() and store.exists()


# ---- Set up ---------------------------------------------------------------


def _empty_setup() -> dict[str, Any]:
    return {"done": False, "accounts": [], "sources": [], "samples": [], "neverSay": [], "voice": "", "approve": True}


def saved_setup(store: MediaStore) -> dict[str, Any]:
    out = _empty_setup()
    if not _live(store):
        return out
    out["done"] = store.read_setting("setup_done") == "1"
    approve = store.read_setting("approve_each")
    out["approve"] = approve != "0"
    for row in store.conn.execute("SELECT id, platform, handle FROM media_accounts WHERE disconnected = 0 "
                                  "ORDER BY created_at, id"):
        out["accounts"].append({"id": row["id"], "platform": row["platform"], "handle": row["handle"]})
    for row in store.conn.execute("SELECT id, kind, name FROM media_sources ORDER BY created_at, id"):
        out["sources"].append({"id": row["id"], "kind": "site" if row["kind"] == "website" else
                               "feed" if row["kind"] == "rss" else row["kind"], "name": row["name"]})
    voice = voices.load(store)
    out["samples"] = list(voice.examples)
    out["neverSay"] = list(voice.banned_phrases)
    out["voice"] = voice.tone if voice.tone in VOICES else ""
    return out


def _free_id(conn, table: str, base: str) -> str:
    """`base`, or `base-2`, `base-3`...: the first id no row of `table` has (slugs lose characters, so two
    different handles can share one)."""
    candidate, n = base, 1
    while conn.execute(f"SELECT 1 FROM {table} WHERE id = ?", (candidate,)).fetchone() is not None:
        n += 1
        candidate = f"{base}-{n}"
    return candidate


def _source_key(kind: str, config: Any) -> tuple:
    """What makes a source the same source, from its stored configuration. A GitHub repo is the same whatever its case.
    A feed or site is its address: only the scheme and host are case-insensitive (the user info, path and query are
    not: ``/News`` and ``/news`` are two pages). Raises ValueError for a configuration that isn't a valid address."""
    if kind == "github":
        return ("github", config["repo"].lower())
    url = urlsplit(config["url"])
    if url.scheme not in ("http", "https") or not url.hostname:
        raise ValueError("not a web address")
    userinfo = url.netloc.rpartition("@")[0]
    port = url.port
    if port == (443 if url.scheme == "https" else 80):
        port = None
    return (url.scheme, userinfo, url.hostname, port, url.path or "/", url.query, url.fragment)


def _source_config(kind: str, name: str) -> dict[str, str]:
    """The configuration a typed source name means, refusing a name that isn't one."""
    if kind == "github":
        if not valid_repo(name):
            raise _invalid("a GitHub source is owner/name")
        return {"repo": name}
    config = {"url": name if "://" in name else f"https://{name}"}
    try:
        public_web_url(config["url"])       # the connectors' own check: a source they would always refuse is never saved
        _source_key(kind, config)
    except (ValueError, TypeError):
        raise _invalid("that isn't a public web address") from None
    return config


def _github_repo(address: str) -> str | None:
    """owner/name where the address is a repository's own page, github.com/owner/name and nothing deeper."""
    try:
        url = urlsplit(address if "://" in address else f"https://{address}")
        host = (url.hostname or "").removeprefix("www.")
    except ValueError:
        return None
    parts = url.path.strip("/").split("/")
    if url.scheme not in ("http", "https") or host != "github.com" or url.query or len(parts) != 2:
        return None
    return f"{parts[0]}/{parts[1].removesuffix('.git')}"


def _stored_key(kind: str, row) -> tuple | None:
    """The identity of a source already stored, or None for a row whose configuration can't be read (it never matches)."""
    try:
        return _source_key(kind, json.loads(row["config_json"]))
    except (ValueError, TypeError, KeyError, AttributeError):
        return None


def _save_source(conn: sqlite3.Connection, kind: str, name: str, now: str) -> sqlite3.Row:
    """Find or insert a source under the store's write lock."""
    config = _source_config(kind, name)
    if kind != "github" and (repo := _github_repo(name)):
        kind, name = "github", repo
        config = _source_config(kind, name)
    key = _source_key(kind, config)
    # A web address is the same source whether it has been read as a feed or as a website.
    same = ("rss", "website") if kind in ("rss", "website") else (kind, kind)
    for row in conn.execute("SELECT * FROM media_sources WHERE kind IN (?, ?) ORDER BY created_at, id", same):
        if _stored_key(kind, row) == key:
            return row
    if conn.execute("SELECT COUNT(*) FROM media_sources").fetchone()[0] >= _SOURCE_LIMIT:
        raise _invalid("a team can save up to 50 sources")
    source_id = _free_id(conn, "media_sources", f"src-{slug(name)}")
    conn.execute(
        "INSERT INTO media_sources (id, kind, name, config_json, created_at) VALUES (?, ?, ?, ?, ?)",
        (source_id, kind, name, json.dumps(config), now),
    )
    return conn.execute("SELECT * FROM media_sources WHERE id = ?", (source_id,)).fetchone()


def add_source(store: MediaStore, body: dict, clock: Clock) -> sqlite3.Row:
    address = _text(body.get("address"), "address", limit=200)
    if not store.switched_on():
        raise ServiceError("conflict", "Media is off", 409)
    with store.transaction() as conn:
        if not store.switched_on():
            raise ServiceError("conflict", "Media is off", 409)
        return _save_source(conn, "website", address, clock.now().isoformat())


def save_setup(store: MediaStore, body: dict, clock: Clock, *, start_drafting: bool = False) -> dict[str, Any]:
    """Save the whole of Set up in one transaction and mark it done last."""
    accounts = body.get("accounts")
    if not isinstance(accounts, list) or len(accounts) > 50:
        raise _invalid("connect at least one account")
    parsed_accounts = []
    for a in accounts:
        if not isinstance(a, dict):
            raise _invalid("an account is a platform and a handle")
        try:
            platform = Platform(a.get("platform"))
        except ValueError:
            raise _invalid("unknown platform") from None
        handle = _text(a.get("handle"), "handle", limit=120)
        parsed_accounts.append((f"{platform.value}-{slug(handle)}", platform, handle))
    sources = body.get("sources", [])
    if not isinstance(sources, list) or len(sources) > _SOURCE_LIMIT:
        raise _invalid("sources must be a list")
    typed_sources = []
    for s in sources:
        if not isinstance(s, dict) or s.get("kind") not in _SOURCE_KINDS:
            raise _invalid("a source is a kind and a name")
        kind = _SOURCE_KINDS[s["kind"]]
        name = _text(s.get("name"), "name", limit=200)
        typed_sources.append((kind, name))
    samples = _texts(body.get("samples", []), "samples")
    never = _texts(body.get("neverSay", []), "neverSay")
    voice_name = body.get("voice")
    if voice_name not in VOICES:
        raise _invalid("voice must be Plain, Warm or Technical")
    approve = body.get("approve")
    if not isinstance(approve, bool):
        raise _invalid("approve must be true or false")
    if not store.switched_on():
        raise ServiceError("conflict", "Media is off", 409)

    now = clock.now().isoformat()
    with store.transaction() as conn:
        already_done = store.read_setting("setup_done") == "1"
        if not parsed_accounts and not already_done:
            raise _invalid("connect at least one account")
        for base, platform, handle in parsed_accounts:
            # The same account on a later setup (same platform and handle) is found, not rewritten: it keeps its id and
            # so its drafts, pause and history. A different identity gets an id no other row has.
            if conn.execute("SELECT 1 FROM media_accounts WHERE platform = ? AND lower(handle) = lower(?) AND disconnected = 0",
                            (platform.value, handle)).fetchone() is None:
                conn.execute("INSERT INTO media_accounts (id, platform, handle, created_at) VALUES (?, ?, ?, ?)",
                             (_free_id(conn, "media_accounts", base), platform.value, handle, now))
        for kind, name in typed_sources:
            _save_source(conn, kind, name, now)
        current = voices.load(store)
        wanted = replace(current, tone=voice_name, banned_phrases=tuple(never), examples=tuple(samples))
        if replace(wanted, version=0) != replace(current, version=0):
            voices.save(store, wanted, clock)
        store.write_setting("approve_each", "1" if approve else "0")
        if conn.execute("SELECT 1 FROM media_team WHERE role = 'Owner'").fetchone() is None:
            owner = _text(body.get("owner", getpass.getuser()), "owner", limit=80)
            conn.execute("INSERT INTO media_team (id, name, note, role, created_at) VALUES (?, ?, 'Owner', 'Owner', ?)",
                         (f"p-{slug(owner)}", owner, now))
        if start_drafting and not already_done:
            store.write_setting("setup_drafting", "1")
        store.write_setting("setup_done", "1")      # last: a setup that failed above is not done
    return saved_setup(store)


# ---- Pause ----------------------------------------------------------------


def _account(store: MediaStore, account_id: str):
    row = store.conn.execute("SELECT * FROM media_accounts WHERE id = ?", (account_id,)).fetchone()
    if row is None:
        raise ServiceError("not_found", "no such account", 404)
    return row


def _when(value: str, now: datetime) -> str:
    at, now = datetime.fromisoformat(value).astimezone(), now.astimezone()
    return f"{at:%H:%M}" if at.date() == now.date() else f"{at:%a %H:%M}"


def _title(text: str | None) -> str:
    line = (text or "").strip().splitlines()
    return line[0][:80] if line else "Post"


def _prefs(store: MediaStore) -> dict[str, Any]:
    return {"mode": store.read_setting("resume_mode") or "one", "askAgain": store.read_setting("resume_ask_again") != "0"}


def pause_info(store: MediaStore, account_id: str, clock: Clock) -> dict[str, Any]:
    account = _account(store, account_id)
    out: dict[str, Any] = {"accountId": account_id, "paused": bool(account["paused"]), **_prefs(store)}
    pause = store.conn.execute("SELECT * FROM media_pauses WHERE account_id = ?", (account_id,)).fetchone()
    if not account["paused"]:
        return out
    now = clock.now()
    paused_at = (datetime.fromisoformat(pause["paused_at"]) if pause else now).astimezone()
    owner = store.conn.execute("SELECT name FROM media_team WHERE role = 'Owner' ORDER BY created_at LIMIT 1").fetchone()
    deliveries = store.conn.execute(
        "SELECT q.id, q.state, q.due_at, q.kind, COALESCE(q.text, d.text) AS text FROM media_deliveries q "
        "JOIN media_drafts d ON d.id = q.draft_id WHERE q.account_id = ? ORDER BY q.due_at, q.id", (account_id,)).fetchall()
    held = [{"id": r["id"], "when": _when(r["due_at"], now), "title": _title(r["text"]),
             "note": "A reply" if r["kind"] in ("reply", "dm") else "A post"}
            for r in deliveries if r["state"] in _HELD]
    unsure = [r for r in deliveries if r["state"] in ("sending", "reconcile_required")]
    out.update({
        "kind": pause["kind"] if pause else "manual",
        "date": f"{paused_at:%A} {paused_at.day} {paused_at:%B}",
        "reason": pause["reason"] if pause else "You paused it",
        "at": f"{paused_at:%H:%M}",
        "canReconnect": owner["name"] if owner else "You",
        "held": held[:3], "more": held[3:], "told": [],
    })
    if unsure:
        last = unsure[-1]
        out["maybeSent"] = {"time": _when(last["due_at"], now), "title": _title(last["text"]),
                            "note": "Not confirmed, and never posted twice"}
    return out


def set_pause(store: MediaStore, account_id: str, body: dict, clock: Clock) -> dict[str, Any]:
    paused = body.get("paused")
    if not isinstance(paused, bool):
        raise _invalid("paused must be true or false")
    if not store.switched_on():
        raise ServiceError("conflict", "Media is off", 409)
    prefs = _prefs(store)
    mode = body.get("mode", prefs["mode"])
    ask_again = body.get("askAgain", prefs["askAgain"])
    if mode not in ("all", "one") or not isinstance(ask_again, bool):
        raise _invalid("mode is all or one, askAgain true or false")
    reason = _text(body["reason"], "reason", limit=200) if "reason" in body else "You paused it"
    now = clock.now()
    with hosted.withdrawal_transaction(store, clock) as (conn, withdrawn):
        account = _account(store, account_id)
        if account["disconnected"]:
            raise ServiceError("conflict", "This account has been disconnected.", 409)
        if paused:
            hosted.cancel_deliveries(store, conn.execute(
                "SELECT * FROM media_deliveries WHERE account_id = ?", (account_id,),
            ).fetchall(), clock, withdrawn=withdrawn, allow_started=True, reopen=True)
            if not account["paused"]:
                conn.execute("UPDATE media_accounts SET paused = 1 WHERE id = ?", (account_id,))
                conn.execute("INSERT OR REPLACE INTO media_pauses (account_id, kind, reason, paused_at) VALUES (?, 'manual', ?, ?)",
                             (account_id, reason, now.isoformat()))
        elif account["paused"]:
            _release(conn, account_id, mode, ask_again, now)
            conn.execute("DELETE FROM media_pauses WHERE account_id = ?", (account_id,))
            conn.execute("UPDATE media_accounts SET paused = 0 WHERE id = ?", (account_id,))
            store.write_setting("resume_mode", mode)
            store.write_setting("resume_ask_again", "1" if ask_again else "0")
    return pause_info(store, account_id, clock)


def disconnect(store: MediaStore, account_id: str, clock: Clock) -> dict:
    if not store.exists():
        raise ServiceError("not_found", "No such account", 404)
    with hosted.withdrawal_transaction(store, clock) as (conn, withdrawn):
        account = _account(store, account_id)
        if not account["disconnected"]:
            rows = conn.execute("SELECT * FROM media_deliveries WHERE account_id = ?", (account_id,)).fetchall()
            if not settings.load(store).hosted_posting and not any(row["hosted_scope"] for row in rows):
                raise ServiceError("not_found", "No hosted account", 404)
            hosted.cancel_deliveries(store, rows, clock, withdrawn=withdrawn,
                                      allow_started=True, disconnect_account=account_id)
            for row in rows:
                if row["hosted_scope"] is None and row["state"] in ("scheduled", "deferred", "hosted_pending"):
                    conn.execute("UPDATE media_deliveries SET state = 'cancelled' WHERE id = ?", (row["id"],))
                    _set_draft_state(conn, row["draft_id"], row["revision"], DraftState.SKIPPED,
                                     clock.now(), expected=DraftState.SCHEDULED)
            conn.execute("UPDATE media_accounts SET paused = 1, disconnected = 1 WHERE id = ?", (account_id,))
    return {"disconnected": account_id}


def _release(conn, account_id: str, mode: str, ask_again: bool, now: datetime) -> None:
    """What waited out the pause goes back in the queue. Anything approved more than a day ago (when the person approved
    it, not when it was queued or is due) asks again first. What was due during the pause goes out all at once or one after another a gap
    apart; what is still due later keeps its time."""
    rows = conn.execute(
        "SELECT q.id, q.draft_id, q.revision, q.due_at, COALESCE(q.approved_at, q.created_at) AS approved_at "
        "FROM media_deliveries q WHERE q.account_id = ? "
        "AND q.state IN ('scheduled', 'deferred') ORDER BY q.due_at, q.id", (account_id,)).fetchall()
    gap = PILOT[Platform(conn.execute("SELECT platform FROM media_accounts WHERE id = ?", (account_id,)).fetchone()[0])].min_gap
    overdue = 0
    for row in rows:
        if ask_again and datetime.fromisoformat(row["approved_at"]) < now - timedelta(days=1):
            conn.execute("UPDATE media_drafts SET state = ?, revision = revision + 1, updated_at = ? "
                         "WHERE id = ? AND revision = ? AND state = 'scheduled'",
                         (DraftState.AWAITING_APPROVAL.value, now.isoformat(), row["draft_id"], row["revision"]))
            conn.execute("DELETE FROM media_deliveries WHERE id = ?", (row["id"],))
        elif datetime.fromisoformat(row["due_at"]) <= now:
            due = now if mode == "all" else now + gap * overdue
            conn.execute("UPDATE media_deliveries SET due_at = ? WHERE id = ?", (due.isoformat(), row["id"]))
            overdue += 1


# ---- Team -----------------------------------------------------------------


def _eligible(row) -> bool:
    return row is not None and row["role"] in APPROVERS and not row["invite"] and not row["away"]


def _covers(choice: str, person) -> bool:
    """Whether `person` (a media_team row, or None) can take a launch the way `choice` says."""
    if choice == "approver":
        return _eligible(person)
    if choice == "phone":
        return person is not None and person["role"] == "Owner" and not person["invite"]
    return person is None


def _launches(store: MediaStore) -> list[dict[str, Any]]:
    """Each private source with embargoed posts: one launch waiting for an approver."""
    out: dict[str, dict[str, Any]] = {}
    for draft in store.conn.execute("SELECT source_item_ids_json FROM media_drafts WHERE state = ?",
                                    (DraftState.EMBARGOED.value,)):
        for item_id in json.loads(draft["source_item_ids_json"]):
            src = store.conn.execute(
                "SELECT s.id, s.name, s.rule_json FROM media_source_items i JOIN media_sources s ON s.id = i.source_id "
                "WHERE i.id = ?", (item_id,)).fetchone()
            if src is None:
                continue
            launch = out.setdefault(src["id"], {"id": src["id"], "title": src["name"], "posts": 0, "when": ""})
            launch["posts"] += 1
            try:
                launch["when"] = launch["when"] or json.loads(src["rule_json"])["unlock"]["ref"]
            except (TypeError, KeyError, ValueError):
                pass
            break
    return [{"id": v["id"], "title": v["title"], "detail": f"{v['posts']} post{'s' if v['posts'] != 1 else ''} held",
             "when": v["when"]} for v in out.values()]


def team(store: MediaStore) -> dict[str, Any]:
    out: dict[str, Any] = {"people": [], "away": None, "jobs": JOBS, "launch": None, "choices": [], "coverage": None}
    if not _live(store):
        return out
    rows = store.conn.execute("SELECT * FROM media_team ORDER BY created_at, id").fetchall()
    for i, r in enumerate(rows):
        person = {"id": r["id"], "name": r["name"], "note": r["note"], "role": r["role"], "tone": i}
        if r["away"]:
            person["away"] = r["away"]
        if r["invite"]:
            person["pending"] = True
        out["people"].append(person)
    away = next((r for r in rows if r["away"]), None)
    if away:
        out["away"] = {"personId": away["id"], "range": away["away"]}
    launches = _launches(store)
    if launches:
        out["launch"] = launches[0]
        owner = next((r for r in rows if r["role"] == "Owner"), None)
        approver = next((r for r in rows if _eligible(r) and r["role"] == "Approver"), None)
        if approver:
            out["choices"].append({"id": "approver", "personId": approver["id"], "suggested": True,
                                   "label": f"Let {approver['name']} approve this launch",
                                   "detail": f"{approver['name']} sees what this launch holds and nothing else private."})
        if owner:
            out["choices"].append({"id": "phone", "personId": owner["id"], "label": f"{owner['name']} approves from the phone",
                                   "detail": "One notification, when it is released."})
            out["choices"].append({"id": "hold", "personId": None, "label": f"Hold it until {owner['name']} is back",
                                   "detail": "The posts wait."})
        saved = store.conn.execute("SELECT * FROM media_coverage WHERE launch_id = ?", (launches[0]["id"],)).fetchone()
        if saved:
            person = next((r for r in rows if r["id"] == saved["person_id"]), None)
            # Checked again on every read: a person who has since lost the role, or gone away, no longer covers it.
            out["coverage"] = {"launchId": saved["launch_id"], "choice": saved["choice"], "personId": saved["person_id"],
                               "eligible": _covers(saved["choice"], person)}
    return out


def _person(store: MediaStore, person_id: str):
    row = store.conn.execute("SELECT * FROM media_team WHERE id = ?", (person_id,)).fetchone()
    if row is None:
        raise ServiceError("not_found", "no such person", 404)
    return row


def set_role(store: MediaStore, person_id: str, body: dict) -> dict[str, Any]:
    role = body.get("role")
    if role not in ROLES or role == "Owner":
        raise _invalid("role is Approver, Outreach or Viewer")
    if not store.switched_on():
        raise ServiceError("conflict", "Media is off", 409)
    with store.transaction() as conn:
        person = _person(store, person_id)
        if person["role"] == "Owner":
            raise _invalid("the owner's role stays")
        conn.execute("UPDATE media_team SET role = ? WHERE id = ?", (role, person_id))
    return team(store)


def invite(store: MediaStore, body: dict, clock: Clock) -> dict[str, Any]:
    """A pending invite: the address is recorded, and nothing is sent."""
    email = _text(body.get("email"), "email", limit=200)
    if not _EMAIL.match(email):
        raise _invalid("that is not an email address")
    if not store.switched_on():
        raise ServiceError("conflict", "Media is off", 409)
    with store.transaction() as conn:
        conn.execute("INSERT INTO media_team (id, name, note, role, invite, created_at) VALUES (?, ?, 'Invite pending', 'Viewer', ?, ?) "
                     "ON CONFLICT(id) DO NOTHING", (f"inv-{slug(email)}", email, email, clock.now().isoformat()))
    return team(store)


def save_coverage(store: MediaStore, body: dict, clock: Clock) -> dict[str, Any]:
    choice = body.get("choice")
    launch_id = body.get("launchId")
    person_id = body.get("personId")
    if choice not in _CHOICES or not isinstance(launch_id, str):
        raise _invalid("choice is approver, phone or hold, for a launch")
    if person_id is not None and not isinstance(person_id, str):
        raise _invalid("personId must be a person")
    if not store.switched_on():
        raise ServiceError("conflict", "Media is off", 409)
    with store.transaction() as conn:
        if launch_id not in {launch["id"] for launch in _launches(store)}:
            raise ServiceError("not_found", "no such launch", 404)
        person = conn.execute("SELECT * FROM media_team WHERE id = ?", (person_id,)).fetchone() if person_id else None
        if (choice == "hold" and person_id is not None) or not _covers(choice, person):
            raise _invalid("that person can't cover this launch that way: an approver who has joined and isn't away, "
                           "the owner for the phone, nobody for hold")
        conn.execute("INSERT INTO media_coverage (launch_id, choice, person_id, saved_at) VALUES (?, ?, ?, ?) "
                     "ON CONFLICT(launch_id) DO UPDATE SET choice = excluded.choice, person_id = excluded.person_id, "
                     "saved_at = excluded.saved_at", (launch_id, choice, person_id, clock.now().isoformat()))
    return team(store)
