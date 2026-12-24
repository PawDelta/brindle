"""Read delivery receipts and the engine's weekly digest for Media Results."""

from datetime import date, datetime, time, timedelta, timezone
from urllib.parse import urlsplit

from brindle.media import digest, hosted, metrics, networks, queue
from brindle.media.clock import Clock
from brindle.media.store import MediaStore
from brindle.media.types import DraftState

_RECEIPT_STATES = {
    queue.DeliveryState.SENT.value: ("sent", "Published"),
    queue.DeliveryState.BLOCKED.value: ("failed", "Publishing blocked"),
    queue.DeliveryState.CANCELLED.value: ("failed", "Closed without publishing"),
    queue.DeliveryState.RECONCILE.value: ("unclear", "Publication could not be confirmed"),
    queue.DeliveryState.PENDING.value: ("held", "Being processed by the network"),
    queue.DeliveryState.SCHEDULED.value: ("held", "In the queue"),
    queue.DeliveryState.DEFERRED.value: ("held", "Waiting for its next publishing slot"),
    queue.DeliveryState.HOSTED.value: ("held", "Scheduled on the server"),
    queue.DeliveryState.HOSTED_PENDING.value: ("held", "Waiting to hand off"),
}


def _week(value: str) -> date:
    week = date.fromisoformat(value)
    if value != week.isoformat() or week.weekday() != 0:
        raise ValueError("Week must be an ISO date for a Monday")
    return week


def _post_link(value: object) -> str | None:
    if not isinstance(value, str):
        return None
    text = value.strip()
    if not text or any(char.isspace() for char in text) or "\\" in text:
        return None
    try:
        url = urlsplit(text if "://" in text else "https://" + text)
        if (url.scheme not in {"http", "https"} or not url.hostname or "." not in url.hostname
                or url.username is not None or url.password is not None):
            return None
        url.port  # Validate an explicitly supplied port.
    except ValueError:
        return None
    return url.netloc + url.path + ("?" + url.query if url.query else "")


def post_url(permalink: object, dry_run: object = False) -> str | None:
    """The live post's address as a browser opens it: none for a dry run or where none is known."""
    link = None if dry_run else _post_link(permalink)
    if link is None:
        return None
    scheme = "http" if str(permalink).strip().lower().startswith("http://") else "https"
    return f"{scheme}://{link}"


def _send(row, stats: metrics.PostStats | None) -> dict:
    at = datetime.fromisoformat(row["at"]).astimezone()        # shown without a zone, so the local one
    state, detail = _RECEIPT_STATES[row["state"]]
    send = {
        "id": row["id"], "draftId": row["draft_id"], "dryRun": bool(row["dry_run"]),
        "day": at.strftime("%a"), "time": at.strftime("%H:%M"), "platform": row["platform"],
        "dateLabel": f"{at:%b} {at.day}, {at.year}",
        "account": row["handle"], "title": row["text"], "state": state,
        "detail": "Dry run" if row["dry_run"] and state == "sent" else detail,
    }
    if state == "sent" and not row["dry_run"]:
        if link := _post_link(row["permalink"]):
            send["url"] = link
        if stats is not None:
            send["stats"] = {"views": stats.impressions, "likes": stats.likes, "reposts": stats.reposts,
                             "replies": stats.replies, "clicks": stats.clicks}
    return send


def _digest_state(store: MediaStore, week: str) -> dict:
    row = store.conn.execute(
        "SELECT read_at, decision FROM media_digest_state WHERE week = ?", (week,),
    ).fetchone()
    return {"read": bool(row and row["read_at"]), "decision": row["decision"] if row else None}


def _digest_data(store: MediaStore, report: digest.WeeklyDigest, now: datetime) -> dict:
    start = date.fromisoformat(report.week)
    end = start + timedelta(days=6)
    totals = report.totals
    snapshots = metrics.read(
        store, start=datetime.combine(start, time.min, tzinfo=timezone.utc),
        end=datetime.combine(end + timedelta(days=1), time.min, tzinfo=timezone.utc), as_of=now,
    )
    platforms = []
    for platform, values in report.by_platform.items():
        posts = [post for post in snapshots if post.platform == platform]
        engagement = {}
        for name in ("likes", "reposts", "replies"):
            counts = [count for post in posts if (count := getattr(post, name)) is not None]
            engagement[name] = sum(counts) if counts else None
        platforms.append({
            "platform": platform.value, "account": networks.RULES[platform].name,
            "posts": values.posts, "views": values.impressions, "clicks": values.clicks, **engagement,
        })
    return {
        "week": report.week, **_digest_state(store, report.week),
        "range": f"{start:%b %d} – {end:%b %d}", "asOf": now.astimezone().strftime("%b %d, %H:%M"),
        "figures": [
            {"label": label, "value": f"{value:,}" if value is not None else "Not reported", "note": ""}
            for label, value in (("Posts", totals.posts), ("Views", totals.impressions),
                                 ("Profile visits", totals.profile_visits), ("Link clicks", totals.clicks))
        ],
        "platforms": platforms, "worked": [], "summary": report.what_worked,
        "change": {"title": report.what_will_change, "why": "", "shares": [], "week": [], "note": ""},
    }


def read(store: MediaStore, week: str | None, clock: Clock, *, delivery_id: str | None = None) -> dict:
    now = clock.now().astimezone(timezone.utc)
    here = now.astimezone()        # receipts are this local week's; the digest stays a UTC week, as it is stored
    receipts = {"dateLabel": here.strftime("%b %d"), "today": here.strftime("%a"),
                "sends": [], "caps": [], "resetAt": ""}
    if not store.switched_on():
        return {"receipts": receipts, "digest": None}
    selected_week = _week(week) if week is not None else None
    monday = here.date() - timedelta(days=here.weekday())
    start = datetime.combine(monday, time.min).astimezone()
    end = datetime.combine(monday + timedelta(days=7), time.min).astimezone()
    stats = metrics.read_by_delivery(store, start=start, end=end, as_of=now)
    if store.exists():
        rows = store.conn.execute(
            """WITH receipts AS (
                   SELECT q.*, COALESCE(q.text, d.text) AS body, a.platform, a.handle,
                          CASE q.state WHEN 'sent' THEN q.sent_at
                               WHEN 'blocked' THEN COALESCE(q.blocked_at, q.due_at)
                               ELSE q.due_at END AS at
                   FROM media_deliveries q
                   JOIN media_drafts d ON d.id = q.draft_id
                   JOIN media_accounts a ON a.id = q.account_id
                   WHERE q.state IN ('sent', 'blocked', 'cancelled', 'reconcile_required')
                      OR (q.state IN ('scheduled', 'deferred', 'hosted', 'hosted_pending')
                          AND d.revision = q.revision AND d.state = 'scheduled')
               )
               SELECT id, draft_id, dry_run, platform, handle, body AS text, state, permalink, at FROM receipts
               WHERE (julianday(at) >= julianday(?) AND julianday(at) < julianday(?)) OR id = ?
               ORDER BY julianday(at) DESC, id""",
            (start.isoformat(), end.isoformat(), delivery_id),
        )
        receipts["sends"] = [_send(row, stats.get(row["id"])) for row in rows]
    report = digest.build(store, clock=clock, week=selected_week)
    return {"receipts": receipts, "digest": _digest_data(store, report, now) if report else None}


def reconcile(store: MediaStore, delivery_id: str, body: dict, clock: Clock) -> dict:
    if not store.switched_on():
        raise PermissionError("Media is off")
    if not store.exists():
        raise LookupError("No such receipt")
    answer = body.get("answer")
    if answer not in ("page", "missing", "unsure"):
        raise ValueError("Invalid reconciliation answer")
    url = _post_link(body.get("link")) if answer == "page" else None
    if answer == "page" and url is None:
        raise ValueError("Enter a valid post link")
    with store.transaction() as conn:
        row = conn.execute("SELECT * FROM media_deliveries WHERE id = ?", (delivery_id,)).fetchone()
        if row is None:
            raise LookupError("No such receipt")
        if row["state"] != queue.DeliveryState.RECONCILE.value or row["dry_run"]:
            raise PermissionError("This receipt no longer needs reconciliation")
        if row["hosted_scope"]:
            if answer == "unsure":
                return {"state": "unclear"}
            if answer == "missing":
                hosted.resolve_delivery(store, row, clock, "not_posted", None)
                return {"state": "failed"}
            if urlsplit(body["link"].strip()).scheme.lower() == "http":
                raise ValueError("Enter an HTTPS post link for this hosted delivery")
            hosted.resolve_delivery(store, row, clock, "posted", f"https://{url}")
            return {"state": "sent", "url": url}
        now = clock.now()
        if url is not None:
            scheme = "http" if urlsplit(body["link"].strip()).scheme.lower() == "http" else "https"
            conn.execute(
                "UPDATE media_deliveries SET state = ?, sent_at = ?, permalink = ? WHERE id = ?",
                (queue.DeliveryState.SENT.value, queue._stamp(now), f"{scheme}://{url}", delivery_id),
            )
            queue._set_draft_state(conn, row["draft_id"], row["revision"], DraftState.SENT, now,
                                   expected=DraftState.SCHEDULED)
            return {"state": "sent", "url": url}
        if answer == "missing":
            if row["pending_json"]:
                # The network may still be processing it: sending again could post twice.
                raise PermissionError("The network may still be processing this post")
            draft = queue._draft(conn, row["draft_id"])
            if draft.revision != row["revision"] or draft.state is not DraftState.SCHEDULED:
                raise PermissionError("This draft has changed")
            account, zone = queue._account(conn, draft)
            policy = queue._decode_pacing(row["pacing_json"], account.platform)
            local_now = now.astimezone(zone) if zone is not None else now
            due = queue._next_slot(conn, draft, policy, local_now, reserve=True)
            if due is None:
                raise PermissionError("The publishing policy has no slot for this draft")
            conn.execute(
                """UPDATE media_deliveries SET state = ?, due_at = ?, remote_id = NULL,
                   permalink = NULL, sent_at = NULL WHERE id = ?""",
                (queue.DeliveryState.DEFERRED.value, queue._stamp(due), delivery_id),
            )
            return {"state": "held"}
        return {"state": "unclear"}


def save_digest_state(store: MediaStore, value: str, body: dict, clock: Clock) -> dict:
    if not store.switched_on():
        raise PermissionError("Media is off")
    week = _week(value).isoformat()
    if not store.exists():
        raise LookupError("No such digest")
    if "read" in body and not isinstance(body["read"], bool):
        raise ValueError("Read must be true or false")
    if "decision" in body and body["decision"] not in ("taken", "left", None):
        raise ValueError("Invalid digest decision")
    with store.transaction() as conn:
        if conn.execute("SELECT 1 FROM media_digests WHERE week = ?", (week,)).fetchone() is None:
            raise LookupError("No such digest")
        conn.execute(
            """INSERT INTO media_digest_state (week, read_at, decision) VALUES (?, ?, ?)
               ON CONFLICT(week) DO UPDATE SET
               read_at = CASE WHEN ? THEN excluded.read_at ELSE media_digest_state.read_at END,
               decision = CASE WHEN ? THEN excluded.decision ELSE media_digest_state.decision END""",
            (week, queue._stamp(clock.now()) if body.get("read") else None, body.get("decision"),
             "read" in body, "decision" in body),
        )
        return _digest_state(store, week)
