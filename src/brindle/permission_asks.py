"""History of permission asks, so how often brindle interrupts the person (and
why) can be measured.

``permission_requests`` rows are deleted once a request is answered; this
module keeps an individual row for each *ask* left to the person or settled
by a saved action. Policy decisions are counted by day. The ask rate is asks
over both. Nothing here raises into the hook: a failure to record is logged only.

An ask starts pending (``resolved_by`` NULL) and is finished by how the hold
for the app's answer ended (``finish_ask``). Its ``wait_seconds`` runs from
the ask to the end of the person's wait, and is NULL where that end can't be
seen: an approval at the CLI's own prompt is only reported by the tool's
PostToolUse, once the tool has run.
"""
from __future__ import annotations

import logging
import struct
import time
from collections import defaultdict
from collections.abc import Iterator

from brindle import paths
from brindle.db import DB, DECISION_COUNTS_SCHEMA

log = logging.getLogger("brindle.permission_asks")

APP_ANSWERS = ("allow_once", "allow_always", "deny")
# The worker's supervisor's answers, while the ask was its (brindle.permission_routing).
SUPERVISOR_ANSWERS = ("supervisor_allow", "supervisor_deny")
# How a hold ended (agents._await_app_answer), besides one of APP_ANSWERS:
#   prompt       the CLI's own prompt took it while held (the person answered there)
#   terminal     the person sent it from the app to the CLI's prompt
#   timeout      the hold ran out; the CLI's prompt asks from then on
#   agent_exit   the agent was closed or stopped
#   daemon_lost  the app's daemon went away; the CLI's prompt asks from then on
# and None when nothing was held (no daemon: straight to the CLI's prompt, "unheld").
UNHELD = "unheld"
ASK_SUFFIX = "; asking the user"
DEFAULT_DAYS = 7
TOP_CAUSES = 10
DAY_SECONDS = 86400
_TIMESTAMP = struct.Struct("<d")
# A bucket's timestamps are split into chunks of at most CHUNK_DECISIONS, so
# recording one decision rewrites a small row, not the whole day's blob.
CHUNK_DECISIONS = 512
_BUCKET = "day = ?1 AND repo_root = ?2 AND kind = ?3 AND cause = ?4 AND outcome = ?5"  # spelling-ok: the PK's own key, stored as given
_ADD_DECISION = (
    "INSERT INTO permission_decision_counts (day, repo_root, kind, cause, outcome, chunk, count, timestamps) "
    "SELECT ?1, ?2, ?3, ?4, ?5, COALESCE((SELECT chunk + (count >= ?6) FROM permission_decision_counts "
    f"WHERE {_BUCKET} ORDER BY chunk DESC LIMIT 1), 0), 1, ?7 WHERE true "
    "ON CONFLICT(day, repo_root, kind, cause, outcome, chunk) DO UPDATE SET "
    "count = count + 1, timestamps = CAST(timestamps || excluded.timestamps AS BLOB)"
)


def _insert(db: DB, *, agent_id: str, repo_root: str, request_id: str | None, kind: str, summary: str,
            reason: str, resolved_by: str | None, outcome: str, wait: float | None) -> int | None:
    try:
        with db.tx() as c:
            return c.execute(
                "INSERT INTO permission_asks (ts, repo_root, agent_id, request_id, kind, summary, "
                "reason, asked, resolved_by, outcome, wait_seconds) VALUES (?,?,?,?,?,?,?,1,?,?,?)",
                (time.time(), paths.native(repo_root), agent_id, request_id, kind, summary[:300], reason,
                 resolved_by, outcome, wait)).lastrowid
    except Exception:  # noqa: BLE001 - measuring must never break the hook
        log.exception("brindle: couldn't record a permission ask")
        return None


def record_decision(db: DB, agent_id: str, repo_root: str, kind: str, summary: str,
                    decision: str, reason: str, saved: bool = False) -> None:
    """A request the policy answered without the person (``decision`` allow or
    deny). One a saved action settled (``saved``: the Decision's) counts as an
    ask it answered."""
    if saved:
        _insert(db, agent_id=agent_id, repo_root=repo_root, request_id=None, kind=kind, summary=summary,
                reason=reason, resolved_by="saved_action", outcome=decision, wait=0.0)
        return
    try:
        ts = time.time()
        root = paths.native(repo_root)
        with db.tx() as c:
            c.execute(_ADD_DECISION, (int(ts // DAY_SECONDS), root, kind, _cause(reason), decision,
                                      CHUNK_DECISIONS, _TIMESTAMP.pack(ts)))
    except Exception:  # noqa: BLE001 - measuring must never break the hook
        log.exception("brindle: couldn't record a permission decision")


def start_ask(db: DB, agent_id: str, repo_root: str, request_id: str, kind: str, summary: str,
              reason: str) -> int | None:
    """A request left to the person, recorded before the wait so an approval at
    the CLI's own prompt during the hold can find it (``resolve_at_prompt``).
    ``ts`` is when the ask began; it is pending until ``finish_ask``."""
    return _insert(db, agent_id=agent_id, repo_root=repo_root, request_id=request_id, kind=kind,
                   summary=summary, reason=reason, resolved_by=None, outcome="pending",
                   wait=None)


def finish_ask(db: DB, ask_id: int | None, ended: str | None, at: float | None = None) -> None:
    """The hold for the app's answer ended, at ``at`` (now when None), as
    ``ended`` says (see APP_ANSWERS, SUPERVISOR_ANSWERS and the exits under
    APP_ANSWERS). The wait is known only when an answer ended the hold: the
    person's, in the app or at the CLI's prompt, or the supervisor's. An ask
    the terminal already resolved is left as it is."""
    if ask_id is None:
        return
    if ended in APP_ANSWERS:
        resolved_by, outcome = "person", "deny" if ended == "deny" else "allow"
    elif ended in SUPERVISOR_ANSWERS:
        resolved_by, outcome = "supervisor", "deny" if ended == "supervisor_deny" else "allow"
    elif ended == "prompt":
        resolved_by, outcome = "person", "prompt"     # allowed or refused there: a PostToolUse tells which
    else:
        resolved_by, outcome = ended or UNHELD, "none" if ended == "agent_exit" else "prompt"
    try:
        with db.tx() as c:
            c.execute("UPDATE permission_asks SET resolved_by=?, outcome=?, "
                      "wait_seconds=CASE WHEN ? THEN ?-ts END WHERE id=? AND outcome='pending'",
                      (resolved_by, outcome, resolved_by in ("person", "supervisor"),
                       time.time() if at is None else at, ask_id))
    except Exception:  # noqa: BLE001
        log.exception("brindle: couldn't finish a permission ask")


def record_unheld_ask(db: DB, agent_id: str, repo_root: str, kind: str, summary: str, reason: str) -> None:
    """An ask that was not held for the app (left straight to the CLI's prompt)."""
    finish_ask(db, start_ask(db, agent_id, repo_root, "", kind, summary, reason), None)


def resolve_at_prompt(db: DB, agent_id: str, request_id: str) -> None:
    """The person approved the request at the CLI's own prompt (its PostToolUse
    came): allow, answered by the person. The wait is left as it is: the
    PostToolUse comes once the tool has run, so its time says nothing about
    when the person answered (the hold's end, if it saw the answer, does)."""
    try:
        with db.tx() as c:
            c.execute("UPDATE permission_asks SET resolved_by='person', outcome='allow' "
                      "WHERE agent_id=? AND request_id=? AND outcome IN ('pending', 'prompt')",
                      (agent_id, request_id))
    except Exception:  # noqa: BLE001
        log.exception("brindle: couldn't resolve a permission ask")


def _cause(reason: str) -> str:
    return reason.removesuffix(ASK_SUFFIX) or "(no policy: left to the CLI)"


def _has_chunks(c) -> bool:
    return any(r[1] == "chunk" for r in c.execute("PRAGMA table_info(permission_decision_counts)"))


def _add_chunks(db: DB) -> None:
    """Rebuild a counts table made before rows were chunked, keeping its counts.
    An old row becomes chunk 0; a full one sends new decisions to chunk 1."""
    if _has_chunks(db.conn):
        return
    with db.tx() as c:
        if _has_chunks(c):
            return
        c.execute("ALTER TABLE permission_decision_counts RENAME TO permission_decision_counts_old")
        c.execute(DECISION_COUNTS_SCHEMA)
        c.execute("INSERT INTO permission_decision_counts (day, repo_root, kind, cause, outcome, chunk, count, "
                  "timestamps) SELECT day, repo_root, kind, cause, outcome, 0, count, timestamps "
                  "FROM permission_decision_counts_old")
        c.execute("DROP TABLE permission_decision_counts_old")


def migrate_decisions(db: DB) -> None:
    """Fold policy rows in one transaction, leaving individual asks untouched."""
    _add_chunks(db)
    if db.conn.execute("SELECT 1 FROM permission_asks INDEXED BY permission_asks_policy "
                       "WHERE asked = 0 LIMIT 1").fetchone() is None:
        return
    with db.tx() as c:
        buckets: dict[tuple[int, str, str, str, str], bytearray] = defaultdict(bytearray)
        for ts, root, kind, reason, outcome in c.execute(
            "SELECT ts, repo_root, kind, reason, outcome FROM permission_asks WHERE asked = 0"
        ):
            key = (int(ts // DAY_SECONDS), root, kind, _cause(reason), outcome)
            buckets[key].extend(_TIMESTAMP.pack(ts))
        size = CHUNK_DECISIONS * _TIMESTAMP.size
        for key, stamps in buckets.items():
            # After any chunks the bucket already has (a newer hook's decisions).
            (last,) = c.execute(f"SELECT MAX(chunk) FROM permission_decision_counts WHERE {_BUCKET}",
                                key).fetchone()
            first = 0 if last is None else last + 1
            parts = (bytes(stamps[i:i + size]) for i in range(0, len(stamps), size))
            c.executemany(
                "INSERT INTO permission_decision_counts (day, repo_root, kind, cause, outcome, chunk, count, "
                "timestamps) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                ((*key, first + n, len(part) // _TIMESTAMP.size, part) for n, part in enumerate(parts)))
        c.execute("DELETE FROM permission_asks WHERE asked = 0")


def _timestamps_since(stamps: bytes, since: float) -> Iterator[float]:
    return (ts for (ts,) in _TIMESTAMP.iter_unpack(stamps) if ts >= since)


def recent_denials(db: DB, since: float, repo_root: str | None, reason_prefix: str) -> list[tuple[str, int]]:
    """Counts by reason, with the most recent denial first."""
    repo_filter, args = "", []
    if repo_root is not None:
        repo_filter, args = f" AND {paths.sql_same('repo_root')}", [paths.sql_arg(repo_root)]
    pattern = reason_prefix + "%"
    with db.snapshot() as c:
        totals = {reason: (count, last) for reason, count, last in c.execute(
            "SELECT reason, COUNT(*), MAX(ts) FROM permission_asks "
            f"WHERE outcome = 'deny' AND ts >= ? AND reason LIKE ?{repo_filter} GROUP BY reason",
            [since, pattern, *args],
        )}
        policy = c.execute(
            "SELECT cause, timestamps FROM permission_decision_counts "
            f"WHERE outcome = 'deny' AND day >= ? AND cause LIKE ?{repo_filter}",
            [since // DAY_SECONDS, pattern, *args],
        ).fetchall()
    for cause, stamps in policy:
        matching = list(_timestamps_since(stamps, since))
        if matching:
            count, last = totals.get(cause, (0, since))
            totals[cause] = (count + len(matching), max(last, max(matching)))
    return [(reason, count) for reason, (count, _) in
            sorted(totals.items(), key=lambda item: (-item[1][1], item[0]))]


def report(db: DB, days: int = DEFAULT_DAYS, repo_root: str | None = None, now: float | None = None) -> dict:
    """The ask rate and top causes over the last ``days`` (all repos, or
    ``repo_root``'s). A pending ask counts as an ask, but not toward who
    answered or the waits; an average wait is over the waits known (None
    when none is)."""
    since = (now if now is not None else time.time()) - days * DAY_SECONDS
    day = since // DAY_SECONDS
    repo_filter, args = "", []
    if repo_root:
        repo_filter, args = f" AND {paths.sql_same('repo_root')}", [paths.sql_arg(repo_root)]
    with db.snapshot() as c:
        # An older hook can still write individual policy rows after migration.
        rows = c.execute(f"SELECT * FROM permission_asks WHERE ts >= ?{repo_filter}", [since, *args]).fetchall()
        full_days = c.execute(
            f"SELECT COALESCE(SUM(count), 0) FROM permission_decision_counts WHERE day > ?{repo_filter}",
            [day, *args],
        ).fetchone()[0]
        partial_day = c.execute(f"SELECT timestamps FROM permission_decision_counts WHERE day = ?{repo_filter}",
                                [day, *args]).fetchall()
    decisions = len(rows) + full_days + sum(1 for (stamps,) in partial_day for _ in _timestamps_since(stamps, since))
    asks = [r for r in rows if r["asked"]]
    by_cause: dict[str, list] = defaultdict(list)
    for r in asks:
        by_cause[_cause(r["reason"])].append(r)
    causes = sorted(by_cause.items(), key=lambda kv: (-len(kv[1]), kv[0]))[:TOP_CAUSES]
    by = lambda key: dict(sorted(_count(r[key] for r in asks).items()))  # noqa: E731
    return {
        "days": days,
        "decisions": decisions,
        "asks": len(asks),
        "ask_rate": len(asks) / decisions if decisions else 0.0,
        "resolved_by": by("resolved_by"),
        "outcomes": by("outcome"),
        "avg_wait_seconds": _avg_wait(asks),
        "causes": [{"reason": cause, "count": len(rs), "kinds": sorted({r["kind"] for r in rs}),
                    "avg_wait_seconds": _avg_wait(rs),
                    "example": rs[-1]["summary"]} for cause, rs in causes],
    }


def _count(values) -> dict[str, int]:
    out: dict[str, int] = defaultdict(int)
    for v in values:
        if v is not None:   # a pending ask: nobody answered it yet
            out[v] += 1
    return out


def _avg_wait(rows) -> float | None:
    waits = [r["wait_seconds"] for r in rows if r["wait_seconds"] is not None]
    return sum(waits) / len(waits) if waits else None


def _seconds(wait: float | None) -> str:
    return "unknown" if wait is None else f"{wait:.1f}s"


def format_report(data: dict) -> str:
    lines = [f"Permission asks, last {data['days']} day(s)",
             f"  hook decisions: {data['decisions']}",
             f"  asks:           {data['asks']}  ({data['ask_rate']:.0%} of decisions)"]
    if data["asks"]:
        lines.append("  answered by:    " + ", ".join(f"{k} {v}" for k, v in data["resolved_by"].items()))
        lines.append("  outcomes:       " + ", ".join(f"{k} {v}" for k, v in data["outcomes"].items()))
        lines.append(f"  average wait:   {_seconds(data['avg_wait_seconds'])}")
        lines.append("\nTop causes:")
        for c in data["causes"]:
            lines.append(f"  {c['count']:>4}  {c['reason']}  [{', '.join(c['kinds'])}; "
                         f"avg wait {_seconds(c['avg_wait_seconds'])}; e.g. {c['example']}]")
    return "\n".join(lines)
