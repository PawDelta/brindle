"""The customer's connections to their email tools: one account per tool, its key in the keystore (the way social
accounts keep theirs: service ``brindle-media-email-<tool>``, account ``<id>``, ``{"value": key}``) and nothing about
the list in the database. A new connection is a dry run until the person turns on live sending for it.
"""

from __future__ import annotations

import logging
import re
from datetime import datetime

from brindle import airgap, keystore
from brindle.media.clock import Clock
from brindle.media.email.providers import REGISTRY, registry_listing
from brindle.media.email.providers.base import (
    Audience, BasicEmailProvider, Credentials, EmailProvider, EmailTransport, ProviderError, Sender,
)
from brindle.media.email.transport import HttpsTransport
from brindle.media.store import MediaStore
from brindle.service.errors import ServiceError

log = logging.getLogger(__name__)

_SENDER_FIELDS = {"senderName": "sender_name", "senderEmail": "sender_email", "replyTo": "reply_to"}
_EMAIL = re.compile(r"[^@\s,;<>]+@[^@\s,;<>]+\.[^@\s,;<>]+")


def transport_for(provider: EmailProvider) -> EmailTransport:
    """The transport a provider talks through. Tests replace this with a fake."""
    return HttpsTransport(provider.request_host_ok)


def _provider(cls: type[EmailProvider], credentials: Credentials | None, *, dry_run: bool) -> EmailProvider:
    provider = cls(None, credentials, dry_run=dry_run)
    if credentials:
        provider.transport = transport_for(provider)
    return provider


def _service(provider_key: str) -> str:
    return f"brindle-media-email-{provider_key}"


def _store_for(provider_key: str, account_id: str):
    return keystore.default_store(_service(provider_key), account_id, label="brindle Media email")


def _connection_key(account_id: str) -> str:
    return f"email_connection:{account_id}"


def _error(error: ProviderError) -> ServiceError:
    status = {"auth": 401, "rate_limited": 429, "unavailable": 503}.get(error.code, 400)
    return ServiceError("invalid" if status == 400 else error.code, error.message, status)


def _need_media(store: MediaStore) -> None:
    if not store.switched_on():
        raise ServiceError("conflict", "Media is off", 409)


def load_credentials(provider_key: str, account_id: str) -> Credentials | None:
    cls = REGISTRY.get(provider_key)
    if cls is None or not re.fullmatch(r"[A-Za-z0-9_-]+", account_id) or airgap.enabled():
        return None
    try:
        record = _store_for(provider_key, account_id).load() or {}
        secret = record.get("value")
        if not isinstance(secret, str):
            return None
        url = record.get("base_url") if cls.info.requires_url else None
        if cls.info.requires_url and not isinstance(url, str):
            return None
        return Credentials(secret, base_url=url, basic_auth=issubclass(cls, BasicEmailProvider))
    except (keystore.CredentialError, OSError, ProviderError):
        log.warning("Media could not read an email credential")
        return None


def provider_for(store: MediaStore, account_id: str, *, live: bool = False) -> tuple[EmailProvider, dict] | None:
    """The provider object for a connected account, and its row. ``live`` is dry-run unless the account is switched
    to live sending."""
    row = store.conn.execute("SELECT * FROM media_email_accounts WHERE id = ?", (account_id,)).fetchone()
    cls = REGISTRY.get(row["provider"]) if row else None
    if row is None or cls is None or not row["connected"]:
        return None
    credentials = load_credentials(row["provider"], account_id)
    provider = _provider(cls, credentials, dry_run=bool(row["dry_run"]) or not live)
    # A keychain write can outlive a failed database commit. Keep the old preferences away from that key.
    previous = store.read_setting(_connection_key(account_id))
    if credentials and previous is not None and previous != provider.connection_id():
        return None
    return provider, dict(row)


def sender_of(row: dict, audience: Audience | None = None) -> Sender:
    """The name and address emails come from: the person's own, else the tool's default for the audience."""
    return Sender(row["sender_name"] or (audience.from_name if audience else ""),
                  row["sender_email"] or (audience.from_email if audience else ""),
                  row["reply_to"])


def view(row, *, audiences: int | None = None) -> dict:
    cls = REGISTRY.get(row["provider"])
    state = "not-connected" if not row["connected"] else "paused" if row["paused"] else "connected"
    return {
        "id": row["id"], "provider": row["provider"], "name": cls.info.name if cls else row["provider"],
        "icon": cls.info.icon if cls else "", "state": state, "live": not row["dry_run"],
        "audienceId": row["audience_id"], "audienceName": row["audience_name"],
        "senderName": row["sender_name"], "senderEmail": row["sender_email"], "replyTo": row["reply_to"],
        "canSchedule": bool(cls and cls.capabilities.can_schedule),
        "segments": bool(cls and cls.capabilities.segments),
    }


def list_accounts(store: MediaStore) -> dict:
    """The registry (what can be connected) and the connections made. Reads open no database while Media is off."""
    data: dict = {"providers": registry_listing(), "accounts": []}
    if store.switched_on() and store.exists():
        data["accounts"] = [view(row) for row in store.conn.execute(
            "SELECT * FROM media_email_accounts ORDER BY created_at, id")]
    return data


_REAPPROVE = "The email account changed. Choose the audience and approve this email again."


def _reset_drafts(store: MediaStore, account_id: str, now: datetime, *, draft_id: str | None = None) -> None:
    # Only locally queued or previewed schedules can be reopened here. The old tool owns any live schedule.
    conn = store.conn
    reset = conn.execute(
        """UPDATE media_email_drafts
           SET audience_id = NULL, audience_name = NULL, segment_id = NULL, segment_name = NULL,
               state = CASE WHEN state IN ('approved', 'scheduled') THEN 'awaiting_approval' ELSE state END,
               delivery_note = CASE WHEN state IN ('approved', 'scheduled') OR ? IS NOT NULL THEN ? END,
               delivery_state = NULL, due_at = NULL, attempt = NULL,
               plan_json = CASE WHEN post_id IN (SELECT post_id FROM media_launch_posts)
                                THEN json_set(COALESCE(json_remove(plan_json, '$.binding', '$.connection'), '{}'),
                                              '$.account_reapproval', 1)
                                ELSE json_remove(plan_json, '$.binding', '$.connection') END,
               revision = revision + 1, updated_at = ?
           WHERE account_id = ? AND (? IS NULL OR id = ?)
             AND COALESCE(delivery_state, '') NOT IN ('sending', 'unconfirmed', 'sent')
             AND (state IN ('awaiting_approval', 'embargoed', 'skipped', 'approved')
                  OR (state = 'scheduled' AND delivery_state IN ('queued', 'previewed')))
           RETURNING post_id, state""",
        (draft_id, _REAPPROVE, now.isoformat(), account_id, draft_id, draft_id),
    )
    # Launch Approve and Send now use the calendar post's revision, even for an email-only launch.
    post_ids = {row["post_id"] for row in reset if row["post_id"] and row["state"] != "skipped"}
    conn.executemany("UPDATE media_calendar_posts SET revision = revision + 1 WHERE id = ? "
                     "AND id IN (SELECT post_id FROM media_launch_posts)", ((post_id,) for post_id in post_ids))


def reset_reopened_draft(store: MediaStore, account_id: str, draft_id: str, now: datetime) -> None:
    """Clear an old account's targeting in the same transaction that reopens its draft."""
    current = store.read_setting(_connection_key(account_id))
    if current is None:
        return
    row = store.conn.execute(
        "SELECT COALESCE(json_extract(plan_json, '$.connection'), json_extract(campaign_json, '$.extra.connection')) "
        "FROM media_email_drafts WHERE id = ? AND account_id = ?",
        (draft_id, account_id),
    ).fetchone()
    if row is not None and row[0] != current:
        _reset_drafts(store, account_id, now, draft_id=draft_id)


def connect(store: MediaStore, provider_key: str, secret: object, clock: Clock, *, base_url: object = None) -> dict:
    """Check the key against the tool, keep it, and make (or refresh) the account. The key is checked before it is
    kept, and a key the tool refuses is never stored."""
    _need_media(store)
    cls = REGISTRY.get(provider_key if isinstance(provider_key, str) else "")
    if cls is None:
        raise ServiceError("invalid", "That email tool is not one Media works with yet.")
    if airgap.enabled():
        raise ServiceError("conflict", "Media cannot reach an email tool while this machine is offline", 409)
    try:
        url = (base_url if isinstance(base_url, str) else "") if cls.info.requires_url else None
        credentials = Credentials(secret if isinstance(secret, str) else "", base_url=url,
                                  basic_auth=issubclass(cls, BasicEmailProvider))
        provider = _provider(cls, credentials, dry_run=True)
        provider.verify()
        audiences = provider.list_audiences()
    except ProviderError as error:
        raise _error(error) from None
    account_id = provider.account_id()
    record = {"value": credentials.reveal()}
    if credentials.base_url:
        record["base_url"] = credentials.base_url
    connection = provider.connection_id()
    key = _connection_key(account_id)
    only = audiences[0] if len(audiences) == 1 else None
    with store.transaction() as conn:
        existing = conn.execute("SELECT * FROM media_email_accounts WHERE id = ?", (account_id,)).fetchone()
        previous = store.read_setting(key)
        if existing is not None and existing["connected"] and previous is None:
            # Older rows still have their original key while connected.
            saved = provider_for(store, account_id)
            previous = saved[0].connection_id() if saved else None
        if existing is None:
            conn.execute(
                "INSERT INTO media_email_accounts (id, provider, audience_id, audience_name, sender_name, sender_email, "
                "created_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
                (account_id, cls.info.key, only.id if only else None, only.name if only else None,
                 only.from_name if only else "", only.from_email if only else "", clock.now().isoformat()),
            )
        elif previous == connection:
            conn.execute("UPDATE media_email_accounts SET connected = 1 WHERE id = ?", (account_id,))
        else:
            conn.execute("UPDATE media_email_accounts SET connected = 1, dry_run = 1, audience_id = NULL, "
                         "audience_name = NULL, sender_name = '', sender_email = '', reply_to = '' WHERE id = ?",
                         (account_id,))
            _reset_drafts(store, account_id, clock.now())
        store.write_setting(key, connection)
        try:
            _store_for(cls.info.key, account_id).save(record)
        except (keystore.CredentialError, OSError):
            raise ServiceError("unavailable", "brindle could not keep the key safely on this computer.", 503) from None
        return view(conn.execute("SELECT * FROM media_email_accounts WHERE id = ?", (account_id,)).fetchone())


def disconnect(store: MediaStore, account_id: str) -> dict:
    _need_media(store)
    with store.transaction() as conn:
        row = conn.execute("SELECT * FROM media_email_accounts WHERE id = ?", (account_id,)).fetchone()
        if row is None:
            raise ServiceError("not_found", "no such email account", 404)
        key = _connection_key(account_id)
        if row["connected"] and store.read_setting(key) is None:
            saved = provider_for(store, account_id)
            if saved and (connection := saved[0].connection_id()):
                store.write_setting(key, connection)
        try:
            _store_for(row["provider"], account_id).delete()
        except (keystore.CredentialError, OSError):
            raise ServiceError("unavailable", "brindle could not remove the key. Try again.", 503) from None
        conn.execute("UPDATE media_email_accounts SET connected = 0, dry_run = 1 WHERE id = ?", (account_id,))
        return view(conn.execute("SELECT * FROM media_email_accounts WHERE id = ?", (account_id,)).fetchone())


def update(store: MediaStore, account_id: str, body: dict, clock: Clock) -> dict:
    """The person's choices for one connection: the audience, who it comes from, paused, live."""
    _need_media(store)
    with store.transaction() as conn:
        row = conn.execute("SELECT * FROM media_email_accounts WHERE id = ?", (account_id,)).fetchone()
        if row is None or not row["connected"]:
            raise ServiceError("not_found", "no such email account", 404)
        changes: dict[str, object] = {}
        for key, column in _SENDER_FIELDS.items():
            if key in body:
                value = body[key]
                if not isinstance(value, str) or len(value) > 200:
                    raise ServiceError("invalid", f"{key} must be text")
                value = value.strip()
                if column != "sender_name" and value and not _EMAIL.fullmatch(value):
                    raise ServiceError("invalid", "That is not an email address.")
                changes[column] = value
        if "audienceId" in body:
            audience, name = body["audienceId"], body.get("audienceName", "")
            if audience is not None and (not isinstance(audience, str) or not isinstance(name, str)):
                raise ServiceError("invalid", "audienceId must be text")
            changes.update(audience_id=audience, audience_name=name if audience else None)
        if "paused" in body:
            if not isinstance(body["paused"], bool):
                raise ServiceError("invalid", "paused must be true or false")
            changes["paused"] = int(body["paused"])
        if "live" in body:
            if not isinstance(body["live"], bool):
                raise ServiceError("invalid", "live must be true or false")
            merged = {**dict(row), **changes}
            if body["live"] and not (merged["audience_id"] and merged["sender_name"] and merged["sender_email"]):
                raise ServiceError("invalid", "Choose who the emails go to and who they come from first.")
            changes["dry_run"] = int(not body["live"])
        if changes:
            conn.execute(f"UPDATE media_email_accounts SET {', '.join(f'{c} = ?' for c in changes)} WHERE id = ?",
                         (*changes.values(), account_id))
        return view(conn.execute("SELECT * FROM media_email_accounts WHERE id = ?", (account_id,)).fetchone())


def audiences(store: MediaStore, account_id: str) -> dict:
    """The audiences in the customer's tool, for the picker: names and sizes, read from the tool each time."""
    _need_media(store)
    found = provider_for(store, account_id)
    if found is None:
        raise ServiceError("not_found", "no such email account", 404)
    provider, _ = found
    try:
        listed = provider.list_audiences()
    except ProviderError as error:
        raise _error(error) from None
    return {"canSegment": provider.capabilities.segments, "audiences": [{
        "id": a.id, "name": a.name, "size": a.size, "kind": a.kind,
        "fromName": a.from_name, "fromEmail": a.from_email,
        "segments": [{"id": s.id, "name": s.name, "size": s.size} for s in a.segments],
    } for a in listed]}
