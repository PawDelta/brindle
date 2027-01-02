"""The local event bus: an append-only ``events`` table that publishers write
and readers tail by id. Rows are short-lived (see :func:`prune`, called by the
cull sweep). Publishing never raises: an event is a notification, and losing
one must not break the action that caused it."""

from __future__ import annotations

import json
import logging
import math
import statistics
import time
from contextlib import contextmanager
from contextvars import ContextVar
from typing import TYPE_CHECKING

from brindle import paths

if TYPE_CHECKING:   # db.py publishes too, so no runtime import back
    from brindle.db import DB, Workspace

log = logging.getLogger(__name__)
RETENTION_SECONDS = 24 * 3600
_COLUMNS = ("repo_root", "root_id", "agent_id", "workspace_id", "task_id")
_filing_plan: ContextVar[tuple[DB, str] | None] = ContextVar("filing_plan", default=None)
# An agent's workspace, repo and session (its topmost ancestor), in one query.
_AGENT_CONTEXT = (
    "WITH RECURSIVE up(id, parent_id, n) AS ("
    " SELECT id, parent_id, 0 FROM agents WHERE id = ?"
    " UNION ALL SELECT a.id, a.parent_id, up.n + 1 FROM agents a JOIN up ON a.id = up.parent_id"
    " WHERE up.n < 64)"
    " SELECT (SELECT id FROM up ORDER BY n DESC LIMIT 1) AS root_id, a.workspace_id, w.repo_root"
    " FROM agents a LEFT JOIN workspaces w ON w.id = a.workspace_id WHERE a.id = ?")


@contextmanager
def defer_library_refresh(db: DB, plan_id: str):
    """Plan readers still receive intermediate changes. The caller files the document on exit."""
    token = _filing_plan.set((db, plan_id))
    try:
        yield
    finally:
        _filing_plan.reset(token)


def publish(db: DB, kind: str, **fields) -> int | None:
    """Append one event and return its id, or None if it couldn't be written.
    The known id columns are stored as columns, everything else as payload."""
    try:
        cols = {k: fields.pop(k, None) for k in _COLUMNS}
        plan_changed = kind == "visual.plan_changed" or (kind == "visual.answered" and fields.get("option") == "approved")
        if (plan_changed or kind == "visual.published") and _filing_plan.get() == (db, fields.get("visual")):
            fields["library_refresh_deferred"] = True
        if plan_changed and "doc_id" not in fields and fields.get("visual"):
            # A chat card knows the Library document, whereas plan readers know the local visual.
            row = db.conn.execute("SELECT doc_id FROM plan_shares WHERE plan_id=?", (fields["visual"],)).fetchone()
            if row is not None and row["doc_id"]:
                fields["doc_id"] = row["doc_id"]
        if cols["repo_root"]:
            cols["repo_root"] = paths.native(cols["repo_root"])   # the spelling workspaces are kept in
        cur = db.conn.execute(
            "INSERT INTO events (ts, kind, repo_root, root_id, agent_id, workspace_id, task_id,"
            " payload) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (time.time(), kind, *cols.values(), json.dumps(fields, default=str)))
        return cur.lastrowid
    except Exception:
        return None


def publish_agent(db: DB, kind: str, agent_id: str, **fields) -> int | None:
    """:func:`publish` an event about agent ``agent_id``, with its workspace,
    repo and session filled in (``fields`` win over them)."""
    try:
        row = db.conn.execute(_AGENT_CONTEXT, (agent_id, agent_id)).fetchone()
        context = dict(row) if row else {}
    except Exception:
        context = {}
    return publish(db, kind, agent_id=agent_id, **{**context, **fields})


def publish_ws(db: DB, kind: str, ws: Workspace, **fields) -> int | None:
    """:func:`publish` an event about workspace ``ws``."""
    return publish(db, kind, **{"workspace_id": ws.id, "repo_root": ws.repo_root, **fields})


def tail(db: DB, since_id: int = 0, *, kinds: tuple[str, ...] | None = None,
         repo_root: str | None = None, root_id: str | None = None, limit: int = 500) -> list[dict]:
    """Events with an id above ``since_id``, oldest first. ``kinds``,
    ``repo_root`` and ``root_id`` (a session) narrow them; None means any."""
    sql, args = "SELECT * FROM events WHERE id > ?", [since_id]
    if kinds:
        sql += f" AND kind IN ({','.join('?' * len(kinds))})"
        args += list(kinds)
    if repo_root is not None:
        sql += f" AND {paths.sql_same('repo_root')}"   # an older row may spell the folder otherwise
        args.append(paths.sql_arg(repo_root))
    if root_id is not None:
        sql += " AND root_id = ?"
        args.append(root_id)
    rows = db.conn.execute(sql + " ORDER BY id LIMIT ?", (*args, limit)).fetchall()
    return [{**dict(r), "payload": json.loads(r["payload"])} for r in rows]


def _percentile(ordered: list[float], q: float) -> float:
    return ordered[max(0, math.ceil(q * len(ordered)) - 1)]


def record_stage(c, day: str, repo: str, stage: str, new: list[float]) -> None:
    """Append durable stage samples inside the caller's write transaction.

    Build stages use ``build:<profile>`` so estimates retain profile history
    after worker cleanup, without changing the shared timing table's key.
    """
    repo = paths.native(repo)
    old = c.execute("SELECT samples FROM stage_timings WHERE day=? AND repo_root=? AND stage=?",
                    (day, repo, stage)).fetchone()  # spelling-ok: the native key of the row replaced below
    values = (json.loads(old["samples"]) if old else []) + new
    c.execute("INSERT OR REPLACE INTO stage_timings (day, repo_root, stage, n, median_s, p90_s, samples)"
              " VALUES (?, ?, ?, ?, ?, ?, ?)",
              (day, repo, stage, len(values), statistics.median(values),
               _percentile(sorted(values), 0.9), json.dumps(values)))


# Events are append-only by id. Pruning can delete an interior row when
# timestamps are out of order, so the extent checks counts as well as bounds.
_STAGE_EVENTS = (" FROM events WHERE ts < ? AND kind IN"
                 " ('pipeline.reported', 'review.started', 'pipeline.review', 'pipeline.merged',"
                 " 'pipeline.removed') AND workspace_id IS NOT NULL")


def stage_event_extent(c, cutoff: float, last_id: int, previous_cutoff: float) -> tuple:
    """Bounds and counts for an append-only stream, including its cached prefix."""
    first, last, count, prefix, previous = c.execute(
        "SELECT min(id), max(id), count(*), count(CASE WHEN id<=? THEN 1 END),"
        " count(CASE WHEN id<=? AND ts<? THEN 1 END)"
        + _STAGE_EVENTS, (last_id, last_id, previous_cutoff, cutoff)).fetchone()
    return first, last or 0, count, prefix, previous


def stage_event_rows(c, cutoff: float, after_id: int | None = None):
    """Read the replay inputs in publication order, optionally after a cached prefix."""
    sql = "SELECT ts, kind, repo_root, workspace_id, agent_id, payload" + _STAGE_EVENTS
    if after_id is None:
        return c.execute(sql + " ORDER BY id", (cutoff,)).fetchall()
    return c.execute(sql + " AND id>? ORDER BY id", (cutoff, after_id)).fetchall()


def open_stages(c) -> dict:
    return {(r[0], r[1], r[2]): r[3] for r in c.execute(
        "SELECT workspace_id, stage, who, ts FROM stage_open")}


def stage_samples(c, cutoff: float) -> tuple[dict, dict]:
    """Read unrolled stage durations and remaining open stages before cutoff.

    Replay retained events over ``stage_open`` without mutating either. The
    estimator and pruning therefore measure the same stages, including a run
    whose start event has already been pruned. Each sample belongs to the day
    its stage ended; rolled-up samples are absent from these retained events.
    """
    return replay_stage_events(stage_event_rows(c, cutoff), open_stages(c))


def replay_stage_events(rows, opened: dict) -> tuple[dict, dict]:
    # (workspace, stage, reviewer or "") -> start ts
    open_at = opened.copy()
    samples: dict[tuple[str, str, str], list[float]] = {}
    days: dict[tuple[int, int], str] = {}

    def end(r, stage: str, who: str = "") -> None:
        began = open_at.pop((r["workspace_id"], stage, who), None)
        if began is not None:
            utc = time.gmtime(r["ts"])
            key = (utc.tm_year, utc.tm_yday)
            day = days.get(key)
            if day is None:
                day = days[key] = time.strftime("%Y-%m-%d", utc)
            samples.setdefault((day, r["repo_root"] or "", stage), []).append(r["ts"] - began)

    for r in rows:
        ws, ts, kind = r["workspace_id"], r["ts"], r["kind"]
        if kind == "pipeline.reported":
            end(r, "fix_round")
            open_at[(ws, "report_to_review", "")] = open_at[(ws, "report_to_merge", "")] = ts
        elif kind == "review.started":
            end(r, "report_to_review")
            open_at[(ws, "review", r["agent_id"] or "")] = ts
        elif kind == "pipeline.review":
            payload = json.loads(r["payload"])
            end(r, "review", payload.get("actor") or "")
            if payload.get("approved") is False:
                open_at[(ws, "fix_round", "")] = ts
        elif kind == "pipeline.merged":
            end(r, "report_to_merge")
        if kind in ("pipeline.merged", "pipeline.removed"):
            open_at = {k: v for k, v in open_at.items() if k[0] != ws}
    return samples, open_at


def _rollup(c, cutoff: float) -> None:
    """Persist stage samples before their events are pruned, atomically."""
    samples, open_at = stage_samples(c, cutoff)
    for (day, repo, stage), new in samples.items():
        record_stage(c, day, repo, stage, new)
    c.execute("DELETE FROM stage_open")
    c.executemany("INSERT INTO stage_open (workspace_id, stage, who, ts) VALUES (?, ?, ?, ?)",
                  [(*k, v) for k, v in open_at.items()])


def prune(db: DB, older_than: float = RETENTION_SECONDS, now: float | None = None) -> int:
    """Delete events older than ``older_than`` seconds; returns how many.
    Preserve pipeline timings and open question timestamps in the same
    transaction before deleting events."""
    now = time.time() if now is None else now
    cutoff = now - older_than
    try:
        with db.tx() as c:
            _rollup(c, cutoff)
            db.preserve_pruned_question_times(cutoff)
            return c.execute("DELETE FROM events WHERE ts < ?", (cutoff,)).rowcount
    except Exception:   # noqa: BLE001 - culling must never break its caller
        log.exception("brindle: couldn't prepare events for pruning. Keeping the events")
        return 0
