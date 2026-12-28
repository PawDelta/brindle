"""Hand approved social posts to the org's posting service and apply its receipts.

Wire contract under /orgs/{org_id}/media/posting

- POST /media-uploads takes MediaUploadRequest and returns {key, upload_url}.
  Use the server's key as-is (org/<org_id>/<sha256>).
- PUT /items/{item_id} takes UploadRequest. The path's item_id is the
  idempotency key. The server returns 201 {created: true, receipt} on creation
  and 200 {created: false, receipt} on replay. Video media references include
  duration_s in seconds from the local composer measurement.
- GET /receipts?after=<changed> returns {receipts, next_cursor}; later pages
  use ?page=<next_cursor> until it is null. The first page overlaps previous
  reads. The next sync starts after the largest applied receipt's changed stamp.
- POST /connect/finish takes {state, code, timezone}, with an IANA timezone.
"""

from __future__ import annotations

import base64
import http.client
import json
import logging
import math
import re
import time
from collections.abc import Callable
from contextlib import closing, contextmanager
from datetime import datetime
from hashlib import sha256
from urllib.parse import SplitResult, parse_qs, quote, urlencode, urlsplit
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from brindle import airgap, filelock, private_file
from brindle.media import batch, drafts, files, queue, settings
from brindle.media.adapters import handoff, parse_stamp
from brindle.media.clock import Clock
from brindle.media.sources import SourceError
from brindle.media.sources.transport import _IO_SECONDS, _connect_public
from brindle.media.sources.website import public_web_url
from brindle.media.store import MediaStore
from brindle.media.types import DraftState, Handoff, Media, MediaKind, Platform, Receipt
from brindle.pro import auth, credentials, license
from brindle.service.errors import ServiceError

log = logging.getLogger(__name__)
_MEDIA_TYPES = {
    MediaKind.IMAGE: {"image/png", "image/jpeg", "image/gif", "image/webp"},
    MediaKind.VIDEO: {"video/mp4", "video/quicktime"},
}
_MEDIA_LIMITS = {MediaKind.IMAGE: 20 * 1024**2, MediaKind.VIDEO: 512 * 1024**2}
_RECEIPT_PROBLEMS = {"sent": (), "needs_checking": ("reconcile_required",), "blocked": ("blocked",)}
_ACTIVE_RECEIPTS = {"queued", "sending", "pending"}
_CONNECT_STATE = re.compile(r"[A-Za-z0-9_-]{43,128}")
_CONNECT_PROBLEMS = {
    (400, "invalid_state"): "Sign-in expired. Connect again.",
    (400, "connect_failed"): "The network refused sign-in.",
    (403, "forbidden"): "An owner or admin must connect this account.",
    (404, "platform_unavailable"): "This network can't be connected yet.",
    (409, "account_limit"): "Your team has reached its account limit.",
    (409, "connect_conflict"): "The account changed or your team reached its account limit.",
    (503, "tokens_unavailable"): "The Encore server can't store network credentials right now.",
}


class HostedError(ValueError):
    pass


class HostedRefusal(HostedError):
    pass


def _require_success(status: int) -> None:
    if 200 <= status < 300:
        return
    error = HostedRefusal if 400 <= status < 500 and status not in (401, 408, 429) else HostedError
    raise error(f"Posting request returned HTTP {status}")


class HostedClient:
    def __init__(self, org_id: str, scope: str, request: Callable[..., tuple[int, dict]]) -> None:
        self.path = f"/orgs/{quote(org_id, safe='')}/media/posting"
        self.scope = scope
        self.request = request

    def _call(self, method: str, path: str, body: dict | None = None) -> dict:
        status, response = self.request(method, self.path + path, auth.JSONBody(body) if body is not None else None)
        _require_success(status)
        return response

    def upload(self, item_id: str, payload: dict) -> dict:
        response = self._call("PUT", f"/items/{item_id}", payload)
        receipt = response.get("receipt")
        if not isinstance(response.get("created"), bool) or not isinstance(receipt, dict):
            raise HostedError("Invalid item upload response")
        identity = receipt.get("item_id"), receipt.get("draft_id"), receipt.get("revision")
        if identity != (item_id, payload["draft_id"], payload["revision"]):
            raise HostedError("Upload returned a receipt for a different item")
        return receipt

    def receipts(self, after: str, *, page_token: str | None = None) -> tuple[list[dict], str | None]:
        query = {"after": after} if page_token is None else {"page": page_token}
        page = self._call("GET", "/receipts?" + urlencode(query))
        rows, cursor = page.get("receipts"), page.get("next_cursor")
        if not isinstance(rows, list) or "next_cursor" not in page or (
            cursor is not None and (not isinstance(cursor, str) or not cursor)
        ):
            raise HostedError("Invalid receipt page")
        return rows, cursor

    def finish_connect(self, *, state: str, code: str, timezone: str) -> dict:
        try:
            ZoneInfo(timezone)
        except (ValueError, ZoneInfoNotFoundError):
            raise HostedError("Invalid connection timezone") from None
        return self._connect_call("/connect/finish", {"state": state, "code": code, "timezone": timezone})

    def start_connect(self, platform: Platform) -> dict:
        reply = self._connect_call(f"/connect/{platform.value}")
        url, expires = reply.get("authorize_url"), reply.get("expires_at")
        if not isinstance(url, str) or type(expires) is not int:
            raise HostedError("Invalid network sign-in response")
        parsed = urlsplit(url)
        if parsed.scheme != "https" or not parsed.hostname or parsed.username is not None:
            raise HostedError("Invalid network sign-in URL")
        states = parse_qs(parsed.query, keep_blank_values=True).get("state", [])
        state = reply.get("state")
        if state is None and len(states) == 1:
            state = states[0]
        if state is None and not states:
            raise ServiceError("platform_unavailable", "This network can't be connected yet.", 404)
        if not isinstance(state, str) or not _CONNECT_STATE.fullmatch(state) or (states and states != [state]):
            raise HostedError("Invalid network sign-in state")
        return {"authorize_url": url, "expires_at": expires, "state": state, "session": self.scope}

    def connect_accounts(self) -> list[dict]:
        status, reply = self.request("GET", self.path + "/accounts", None)
        if status == 401:
            raise ServiceError("signed_out", "Sign in to the Encore server first.", 403)
        _require_success(status)
        rows = reply.get("accounts")
        if not isinstance(rows, list):
            raise HostedError("Invalid accounts response")
        return [_connected_account(row) for row in rows]

    def _connect_call(self, path: str, body: dict | None = None) -> dict:
        status, reply = self.request("POST", self.path + path, auth.JSONBody(body) if body is not None else None)
        problem = reply.get("error")
        if status == 401:
            raise ServiceError("signed_out", "Sign in to the Encore server first.", 403)
        message = _CONNECT_PROBLEMS.get((status, problem)) if isinstance(problem, str) else None
        if message:
            raise ServiceError("connect_forbidden" if problem == "forbidden" else problem, message, status)
        _require_success(status)
        return reply

    def cancel(self, item_id: str) -> dict | None:
        status, body = self.request("DELETE", f"{self.path}/items/{quote(item_id, safe='')}", None)
        # A previously cancelled item answers with the current receipt on a second DELETE.
        if status == 404 and body.get("error") == "not_found":
            return None
        if status != 409:
            _require_success(status)
        receipt = body.get("receipt")
        if not isinstance(receipt, dict):
            raise HostedError("Cancellation returned no receipt")
        return receipt

    def resolve(self, item_id: str, outcome: str, permalink: str | None) -> dict | None:
        body = self._call("POST", f"/items/{quote(item_id, safe='')}/resolve",
                          {"outcome": outcome, "permalink": permalink})
        return body.get("receipt")

    def disconnect(self, account_id: str) -> bool:
        status, body = self.request("DELETE", f"{self.path}/accounts/{quote(account_id, safe='')}", None)
        # The server reports already revoking or already removed accounts as absent.
        if status == 404 and body.get("error") == "not_found":
            return False
        _require_success(status)
        return True

    def media_ref(self, media: Media) -> dict:
        """Hash and stage the actual bytes, then PUT them without org credentials."""
        if media.kind is MediaKind.VIDEO and (not math.isfinite(media.seconds) or media.seconds <= 0):
            raise HostedRefusal("Hosted video needs a measured duration")
        limit = _MEDIA_LIMITS[media.kind]
        digest = sha256()
        size = 0
        with private_file.open_temp() as file:
            with _source(media.url) as (content_type, stream):
                if content_type not in _MEDIA_TYPES[media.kind]:
                    raise HostedRefusal("Unsupported media type")
                while chunk := stream.read(1024**2):
                    size += len(chunk)
                    if size > limit:
                        raise HostedRefusal("Media exceeds the upload limit")
                    digest.update(chunk)
                    file.write(chunk)
            if not size:
                raise HostedRefusal("Media is empty")
            checksum = digest.hexdigest()
            grant = self._call("POST", "/media-uploads",
                               {"sha256": checksum, "size": size, "content_type": content_type})
            target, key = grant.get("upload_url"), grant.get("key")
            if not isinstance(target, str) or not isinstance(key, str) or not key:
                raise HostedError("Invalid media upload grant")
            target = _https_url(target)
            file.seek(0)
            headers = {"Content-Type": content_type, "Content-Length": str(size),
                       "x-amz-checksum-sha256": base64.b64encode(digest.digest()).decode("ascii")}
            with _public_connection(target) as writer:
                writer.request("PUT", _target(target), file, headers)
                with writer.getresponse() as response:
                    _require_success(response.status)
        ref: dict[str, str | float] = {"key": key, "sha256": checksum, "kind": media.kind.value, "alt": media.alt}
        if media.kind is MediaKind.VIDEO:
            ref["duration_s"] = float(media.seconds)
        return ref


@contextmanager
def _source(url: str):
    """``(content type, readable)`` of a post's picture or video: a file added here, or the one at its address."""
    if files.is_local(url):
        try:
            content_type, path = files.content_type(url), files.path_of(url)
        except ValueError as failure:
            raise HostedRefusal(str(failure)) from None
        with path.open("rb") as kept:
            yield content_type, kept
        return
    source = _https_url(url)
    with _public_connection(source) as reader:
        reader.request("GET", _target(source))
        with reader.getresponse() as response:
            if 300 <= response.status < 400:
                raise HostedRefusal("Media URL redirects")
            _require_success(response.status)
            yield (response.getheader("Content-Type") or "").partition(";")[0].strip().lower(), response


def _https_url(url: str) -> SplitResult:
    airgap.guard(url, "Hosted Media")
    try:
        parsed = urlsplit(public_web_url(url))
    except ValueError:
        raise HostedRefusal("Invalid media URL") from None
    if parsed.scheme != "https":
        raise HostedRefusal("Hosted Media requires HTTPS")
    return parsed


def _target(url: SplitResult) -> str:
    return url.path + (f"?{url.query}" if url.query else "")


def _public_connection(url: SplitResult):
    connection = http.client.HTTPSConnection(url.hostname, url.port, timeout=_IO_SECONDS)
    connection._create_connection = _connect_public
    return closing(connection)


def _client() -> HostedClient:
    store = credentials.default_store()
    pinned = auth.warm_pin(store)
    if pinned is not None:
        store, record = pinned
        client = auth.Client(record.get("base_url"))

        def request(method, path, body):
            return auth.authed(client, store, method, path, body)
    else:
        record = store.load() or {}
        if not record.get("refresh_token"):
            raise HostedError("Hosted Media requires sign-in")
        if float(record.get("access_expires_at") or 0) <= time.time() + auth.ACCESS_SLACK:
            record = auth.refresh_captured(store, record)
        client = auth.Client(record.get("base_url"))

        def request(method, path, body):
            return client.call(method, path, body, token=record["access_token"])

    entitlement = license.verify(record.get("entitlement") or "", issuer=client.base)
    scope = sha256(json.dumps([client.base, entitlement.org_id, entitlement.sub]).encode()).hexdigest()
    return HostedClient(entitlement.org_id, scope, request)


_FAILURES = (ValueError, OSError, http.client.HTTPException, SourceError, airgap.AirGapError,
             auth.AuthError, credentials.CredentialError, license.LicenseError)


def _connected_account(row: object) -> dict:
    if not isinstance(row, dict) or not all(isinstance(row.get(k), str) and row[k]
                                             for k in ("account_id", "platform", "handle", "status")):
        raise HostedError("Invalid connected account")
    return {key: row[key] for key in ("account_id", "platform", "handle", "status")}


@contextmanager
def connect_client(store: str | None = None):
    """The connected server's posting API. ``store`` names the session a write was meant for."""
    from brindle.media.server_client import MediaServerClient, require_store

    server = MediaServerClient.connected()
    if server is None:
        raise ServiceError("signed_out", "Sign in to the Encore server first.", 403)
    require_store(store, server.revision)
    team, session = server.posting_identity()
    try:
        yield HostedClient(team, session, server.posting_request)
    except _FAILURES:
        raise ServiceError("connect_unavailable", "Could not reach network sign-in.", 502) from None


def complete_connect(client: HostedClient, body: dict) -> dict:
    state, code, timezone = (body.get(key) for key in ("state", "code", "timezone"))
    if (not isinstance(state, str) or not _CONNECT_STATE.fullmatch(state)
            or not isinstance(code, str) or not re.fullmatch(r"[A-Za-z0-9._~+/=-]{1,2113}", code)
            or not isinstance(timezone, str) or not 0 < len(timezone) <= 64):
        raise ServiceError("invalid", "The network sign-in response is invalid.")
    if body.get("session") != client.scope:
        raise ServiceError("signed_out", "Sign in to the Encore server first.", 403)
    row = _connected_account(client.finish_connect(state=state, code=code, timezone=timezone).get("account"))
    if row["status"] != "connected":
        raise HostedError("Network sign-in did not connect the account")
    return {"account": row}


@contextmanager
def _mutation(store: MediaStore):
    try:
        with _lock(store):
            yield _client()
    except _FAILURES as exc:
        log.warning("Hosted Media change could not be confirmed (%s)", type(exc).__name__)
        raise ServiceError("conflict", "The posting service could not confirm this change.", 409) from None


def _check_identity(data: dict | None, row) -> dict:
    if not isinstance(data, dict) or (data.get("item_id"), data.get("draft_id"), data.get("revision")) != (
        row["id"], row["draft_id"], row["revision"],
    ):
        raise HostedError("Posting receipt does not match the delivery")
    return data


def can_withdraw(row) -> bool:
    return bool(row["hosted_scope"]) and (row["state"] in ("hosted_pending", "hosted")
                                         or row["state"] == "blocked" and row["hosted_problem"] == "upload_refused")


def _close_withdrawn(store: MediaStore, row, clock: Clock, *, reopen: bool) -> None:
    conn = store.conn
    current = conn.execute("SELECT * FROM media_deliveries WHERE id = ?", (row["id"],)).fetchone()
    if (current is None or current["hosted_scope"] != row["hosted_scope"]
            or not (can_withdraw(current) or current["state"] == "cancelled")):
        return
    conn.execute("UPDATE media_deliveries SET state = 'cancelled', hosted_payload = NULL, hosted_problem = NULL "
                 "WHERE id = ?", (row["id"],))
    if reopen:
        now = clock.now()
        plan = batch.draft_plan(store, row["draft_id"])
        due = datetime.fromisoformat(row["due_at"])
        planned_at = plan.get("at")
        if due > now and (not planned_at or due > datetime.fromisoformat(planned_at)):
            plan["at"] = row["due_at"]
        conn.execute(
            """UPDATE media_drafts SET state = 'awaiting_approval', revision = revision + 1,
                                      updated_at = ?, plan_json = ?
               WHERE id = ? AND revision = ? AND state IN ('scheduled', 'skipped')""",
            (queue._stamp(now), json.dumps(plan) if plan else None, row["draft_id"], row["revision"]),
        )
    else:
        queue._set_draft_state(conn, row["draft_id"], row["revision"], DraftState.SKIPPED,
                               clock.now(), expected=DraftState.SCHEDULED)


@contextmanager
def withdrawal_transaction(store: MediaStore, clock: Clock):
    """Recover confirmed server withdrawals if the overall local change rolls back. Nested in another one (a launch
    moving its posts), it shares that one's list, so the outermost recovers them after the whole change rolls back."""
    with store.queue_lock:
        outer = store.withdrawn
        if outer is None or not store.conn.in_transaction:
            yield from _withdrawal_transaction(store, clock)
            return
        mark = len(outer)
        try:
            with store.transaction() as conn:
                yield conn, outer
        except Exception:
            # This part rolled back but the change goes on: put its withdrawn posts back now. They stay listed, so
            # they are put back again if the whole change rolls back too.
            for row in outer[mark:]:
                _close_withdrawn(store, row, clock, reopen=True)
            raise


def _withdrawal_transaction(store: MediaStore, clock: Clock):
    withdrawn = []
    store.withdrawn = withdrawn
    try:
        with store.transaction() as conn:
            yield conn, withdrawn
    except Exception as exc:
        store.withdrawn = None
        if withdrawn:
            with store.transaction():
                for row in withdrawn:
                    _close_withdrawn(store, row, clock, reopen=True)
            if isinstance(exc, ServiceError):
                raise ServiceError(exc.code, f"{exc.message} Withdrawn posts are back for approval.",
                                   exc.http_status, **exc.extra) from exc
        raise
    finally:
        store.withdrawn = None


def cancel_deliveries(store: MediaStore, rows, clock: Clock, *, withdrawn: list | None = None,
                      allow_started: bool = False, reopen: bool = False,
                      disconnect_account: str | None = None) -> None:
    """Withdraw server-owned rows while their caller holds the local write transaction."""
    active = [row for row in rows if can_withdraw(row)]
    if not active and disconnect_account is None:
        return
    with _mutation(store) as client:
        if any(row["hosted_scope"] != client.scope for row in active):
            raise HostedError("Posting account changed")
        for row in active:
            receipt = client.cancel(row["id"])
            if receipt is not None:
                receipt = _check_identity(receipt, row)
                if receipt.get("state") != "cancelled" and not allow_started:
                    raise ServiceError("conflict", "The server has already started this delivery.", 409)
                _apply_receipt(store, client, receipt, clock)
                if receipt.get("state") != "cancelled":
                    continue
            if withdrawn is not None:
                withdrawn.append(row)
            _close_withdrawn(store, row, clock, reopen=reopen)
        if disconnect_account is not None:
            historical_scopes = {row["hosted_scope"] for row in rows if row["hosted_scope"]}
            if not client.disconnect(disconnect_account) and historical_scopes and client.scope not in historical_scopes:
                raise ServiceError("conflict", "Sign in to the posting account before disconnecting it.", 409)


def _source_problems(store: MediaStore, row, clock: Clock) -> tuple[str, ...]:
    draft = queue._draft(store.conn, row["draft_id"])
    if draft.revision != row["revision"] or draft.state is not DraftState.SCHEDULED:
        return ()
    return queue.source_problems(store, draft, clock.now(),
                                 released_rule=queue.released_rule(store.conn, draft.id, draft.revision))


def withdraw_changed_sources(store: MediaStore, clock: Clock) -> None:
    """Take back what a source no longer allows. The service publishes at the due time without asking, so this runs
    when a rule changes and again in every Media pass, which retries one that could not be confirmed."""
    if airgap.enabled() or not store.exists() or not store.switched_on():
        return
    rows = store.conn.execute("SELECT * FROM media_deliveries WHERE hosted_scope IS NOT NULL "
                              "AND state IN ('hosted_pending', 'hosted', 'blocked')").fetchall()
    for row in rows:
        if not can_withdraw(row) or not _source_problems(store, row, clock):
            continue
        try:
            with withdrawal_transaction(store, clock) as (conn, withdrawn):
                current = conn.execute("SELECT * FROM media_deliveries WHERE id = ?", (row["id"],)).fetchone()
                # asked again now that no rule edit can come between the answer and the cancel
                if current is not None and can_withdraw(current) and (
                        problems := _source_problems(store, current, clock)):
                    cancel_deliveries(store, (current,), clock, withdrawn=withdrawn, reopen=True)
                    conn.execute(
                        """UPDATE media_drafts SET state = 'embargoed', revision = revision + 1, batch_id = NULL,
                                  reasons_json = ?, updated_at = ?
                           WHERE id = ? AND revision = ? AND state = 'awaiting_approval'""",
                        (json.dumps(problems), queue._stamp(clock.now()), row["draft_id"], row["revision"] + 1),
                    )
        except (ServiceError, *_FAILURES) as exc:
            log.warning("Hosted Media withdrawal deferred (%s)", type(exc).__name__)


def resolve_delivery(store: MediaStore, row, clock: Clock, outcome: str, permalink: str | None) -> None:
    with _mutation(store) as client:
        if row["hosted_scope"] != client.scope:
            raise HostedError("Posting account changed")
        receipt = _check_identity(client.resolve(row["id"], outcome, permalink), row)
        expected = "sent" if outcome == "posted" else "cancelled"
        if receipt.get("state") != expected:
            raise HostedError("The posting service did not settle this delivery")
        _apply_receipt(store, client, receipt, clock)


def _payload(store: MediaStore, client: HostedClient, row) -> dict:
    if row["hosted_payload"]:
        return json.loads(row["hosted_payload"])
    draft = queue._draft(store.conn, row["draft_id"])
    if (draft.revision != row["revision"] or draft.state is not DraftState.SCHEDULED
            or draft.account_id != row["account_id"] or draft.kind.value != row["kind"]
            or handoff(draft) is not Handoff.BRINDLE or draft.text != row["text"]
            or drafts.content_hash(draft.text) != row["text_sha256"]):
        raise HostedRefusal("Approved revision no longer matches")
    return {
        "approval_id": row["approval_id"], "draft_id": draft.id, "revision": draft.revision,
        "account_id": draft.account_id, "kind": draft.kind.value, "warm": draft.warm,
        "text": draft.text, "text_sha256": row["text_sha256"],
        "due_at": int(queue._delivery(row).due_at.timestamp()),
        "target": draft.target, "title": draft.title, "privacy": draft.privacy,
        "media": [client.media_ref(media) for media in draft.media],
    }


def _block_handoff(store: MediaStore, item_id: str, clock: Clock, *, staged_only: bool = False, keep_scope: bool = False) -> None:
    with store.transaction() as conn:
        conn.execute(
            """UPDATE media_deliveries SET state = 'blocked', blocked_at = ?,
                   hosted_scope = CASE WHEN ? THEN hosted_scope ELSE NULL END, hosted_payload = NULL,
                   hosted_problem = 'upload_refused'
               WHERE id = ? AND state = 'hosted_pending' AND (NOT ? OR hosted_scope IS NULL)""",
            (queue._stamp(clock.now()), keep_scope, item_id, staged_only),
        )
    log.warning("Hosted Media handoff refused")


def _upload(store: MediaStore, client: HostedClient, row, clock: Clock) -> None:
    try:
        prepared = _payload(store, client, row)
    except HostedRefusal:
        _block_handoff(store, row["id"], clock, staged_only=True)
        return
    # Only the item PUT needs exclusive ownership. Media staging can be discarded
    # if the person changes the approval or pauses the account in the meantime.
    with _lock(store):
        with store.transaction() as conn:
            prefs = settings.load(store)
            current = conn.execute(
                """SELECT q.* FROM media_deliveries q JOIN media_accounts a ON a.id = q.account_id
                   WHERE q.id = ? AND q.state = 'hosted_pending' AND (q.hosted_scope IS NULL OR q.hosted_scope = ?)
                     AND a.paused = 0 AND a.dry_run = 0""",
                (row["id"], client.scope),
            ).fetchone()
            if not prefs.hosted_posting or prefs.dry_run or current is None:
                return
            if current["hosted_scope"] is None and queue._hold_if_source_changed(
                store, current, queue._draft(conn, current["draft_id"]), clock.now(),
            ):
                return
            if current["hosted_scope"] is not None and _source_problems(store, current, clock):
                return      # an unconfirmed upload is withdrawn, never sent again
            previous = current["hosted_payload"]
            payload = json.loads(previous) if previous else prepared
            conn.execute("UPDATE media_deliveries SET hosted_scope = ?, hosted_payload = ? WHERE id = ?",
                         (client.scope, json.dumps(payload), row["id"]))
        try:
            receipt = client.upload(row["id"], payload)
        except HostedRefusal:
            _block_handoff(store, row["id"], clock, keep_scope=bool(previous))
            return
        with store.transaction() as conn:
            conn.execute(
                "UPDATE media_deliveries SET state = 'hosted', hosted_payload = NULL WHERE id = ? AND state = 'hosted_pending'",
                (row["id"],),
            )
            _apply_receipt(store, client, receipt, clock)


def _sync(store: MediaStore, client: HostedClient, clock: Clock) -> None:
    key = f"hosted_receipts:{client.scope}"
    after = latest = store.read_setting(key) or ""
    page_token: str | None = None
    visited: set[str] = set()
    while store.switched_on():
        receipts, page_token = client.receipts(after, page_token=page_token)
        with store.transaction():
            for receipt in receipts:
                try:
                    stamp = _apply_receipt(store, client, receipt, clock)
                except HostedError:
                    log.warning("Hosted Media skipped a malformed receipt")
                    continue
                if stamp is not None:
                    latest = max(latest, stamp)
            if page_token is None:
                if latest > (store.read_setting(key) or ""):
                    store.write_setting(key, latest)
                return
        if page_token in visited:
            raise HostedError("Receipt pagination repeated a page")
        visited.add(page_token)


def _apply_receipt(store: MediaStore, client: HostedClient, data: dict, clock: Clock) -> str | None:
    if not isinstance(data, dict) or not isinstance(data.get("state"), str):
        raise HostedError("Invalid posting receipt")
    state = data["state"]
    if state not in _RECEIPT_PROBLEMS and state not in _ACTIVE_RECEIPTS and state != "cancelled":
        raise HostedError("Unknown posting receipt state")
    identity = data.get("item_id"), data.get("draft_id"), data.get("revision")
    stamp = data.get("changed")
    if not (isinstance(identity[0], str) and isinstance(identity[1], str)
            and type(identity[2]) is int and isinstance(stamp, str) and stamp):
        raise HostedError("Invalid posting receipt")
    tick, separator, item = stamp.partition("#")
    if len(tick) != 13 or not tick.isascii() or not tick.isdecimal() or not separator or item != identity[0]:
        raise HostedError("Invalid receipt change stamp")
    remote_id, permalink, problem = data.get("remote_id"), data.get("permalink"), data.get("problem")
    sent_at = parse_stamp(data.get("sent_at"))
    if any(value is not None and not isinstance(value, str) for value in (remote_id, permalink, problem)):
        raise HostedError("Invalid posting receipt fields")
    if data.get("sent_at") is not None and sent_at is None:
        raise HostedError("Invalid posting receipt time")
    if state == "sent" and not (remote_id or permalink):
        raise HostedError("Sent receipt has no post identity")
    conn = store.conn
    row = conn.execute(
        """SELECT q.*, a.platform FROM media_deliveries q JOIN media_accounts a ON a.id = q.account_id
           WHERE q.id = ? AND q.draft_id = ? AND q.revision = ? AND q.hosted_scope = ?
             AND q.state IN ('hosted_pending', 'hosted', 'reconcile_required', 'sent', 'blocked', 'cancelled')""",
        (*identity, client.scope),
    ).fetchone()
    if row is None:
        return None
    if (stamp < (row["hosted_changed"] or "") or row["state"] in ("sent", "cancelled")
            or row["state"] == "blocked" and row["hosted_problem"] != "upload_refused"):
        return stamp
    if state in _ACTIVE_RECEIPTS:
        conn.execute("UPDATE media_deliveries SET state = 'hosted' WHERE id = ? AND state IN ('hosted_pending', 'blocked')",
                     (row["id"],))
    elif state == "cancelled":
        conn.execute("UPDATE media_deliveries SET state = 'cancelled' WHERE id = ?", (row["id"],))
        queue._set_draft_state(conn, row["draft_id"], row["revision"], DraftState.SKIPPED,
                               clock.now(), expected=DraftState.SCHEDULED)
    elif state != "needs_checking" or row["state"] != "reconcile_required":
        receipt = Receipt(Platform(row["platform"]), row["draft_id"], row["revision"], False,
                          remote_id=remote_id, permalink=permalink, sent_at=sent_at, problems=_RECEIPT_PROBLEMS[state])
        queue._record(conn, row, receipt, clock.now(),
                      confirmed_link=state == "sent" and bool(receipt.permalink))
    conn.execute("UPDATE media_deliveries SET hosted_changed = ?, hosted_payload = NULL, hosted_problem = ? WHERE id = ?",
                 (stamp, "server_cancelled" if state == "cancelled" and problem == "disconnected" else None, row["id"]))
    return stamp


def flush(store: MediaStore, clock: Clock) -> None:
    """Hand off approvals and catch up on receipts in the normal Media pass."""
    if not store.exists() or not store.switched_on():
        return
    try:
        _flush(store, clock)
    except _FAILURES as exc:
        log.warning("Hosted Media sync deferred (%s)", type(exc).__name__)


def _lock(store: MediaStore):
    return filelock.locked(store.path.with_suffix(".hosted.lock"), blocking=False)


def _flush(store: MediaStore, clock: Clock) -> None:
    prefs = settings.load(store)
    if not prefs.hosted_posting:
        with store.transaction() as conn:
            conn.execute("UPDATE media_deliveries SET state = 'scheduled' "
                         "WHERE state = 'hosted_pending' AND hosted_scope IS NULL")
    if airgap.enabled():
        return

    pending = store.conn.execute(
        """SELECT q.*, p.text_sha256 FROM media_deliveries q JOIN media_post_approvals p ON p.id = q.approval_id
           JOIN media_accounts a ON a.id = q.account_id
           WHERE q.state = 'hosted_pending' AND a.paused = 0 AND a.dry_run = 0 ORDER BY q.created_at, q.id"""
    ).fetchall() if prefs.hosted_posting and not prefs.dry_run else []
    has_hosted = store.conn.execute(
        "SELECT 1 FROM media_deliveries WHERE hosted_scope IS NOT NULL LIMIT 1"
    ).fetchone() is not None
    if not pending and not has_hosted:
        return
    client = _client()
    if has_hosted:
        try:
            _sync(store, client, clock)
        except _FAILURES as exc:
            log.warning("Hosted Media receipt sync deferred (%s)", type(exc).__name__)
        withdraw_changed_sources(store, clock)
    for row in pending:
        if row["hosted_scope"] not in (None, client.scope):
            continue
        if row["hosted_scope"] is not None and store.conn.execute(
            "SELECT 1 FROM media_deliveries WHERE id = ? AND state = 'hosted_pending'", (row["id"],),
        ).fetchone() is None:
            continue
        try:
            _upload(store, client, row, clock)
        except BlockingIOError:
            continue
        except _FAILURES as exc:
            log.warning("Hosted Media handoff deferred (%s)", type(exc).__name__)
