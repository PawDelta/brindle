"""Batched reads for one sidebar rendering, sharing its caller's connection.

The view and review helpers keep their usual DB interface, but repeated small
lookups read these per-render indexes. Nothing survives the rendering: writes
and reads not listed here still use DB normally. This is not a connection owner.
"""

import json
import sqlite3
import time
from collections import defaultdict
from functools import cached_property
from pathlib import Path

from brindle import paths, usage
from brindle.chat import _QUEUE as chat_queue
from brindle.db import DB, Agent, AgentWait, Autopilot, Review, SessionRepo, Workspace, _load


_BATCHED_MARKS = (chat_queue, "pipeline-escalated")


class ViewReads(DB):
    def __init__(self, db: DB, *, finished_reviews: set[str] | None = None) -> None:
        self.conn = db.conn
        self._db = db
        self._finished_reviews = finished_reviews

    @property
    def writer(self) -> DB:
        """The caller's: its own connection, or a reader's writer (DB.reader)."""
        return self._db.writer

    @cached_property
    def _agents(self):
        return {a.id: a for a in super().list_agents(exclude_workspaces=self._finished_reviews)}

    @cached_property
    def _by_workspace(self):
        rows = defaultdict(list)
        for a in self._agents.values():
            rows[a.workspace_id].append(a)
        return rows

    @cached_property
    def _children(self):
        rows = defaultdict(list)
        for a in self._agents.values():
            rows[a.parent_id].append(a)
        return rows

    def list_agents(self, workspace_id: str | None = None) -> list[Agent]:
        return list(self._by_workspace[workspace_id] if workspace_id else self._agents.values())

    def get_agent(self, agent_id: str) -> Agent | None:
        agent = self._agents.get(agent_id)
        if agent is None and self._finished_reviews:
            # A visible agent can still refer to a finished reviewer.
            return super().get_agent(agent_id)
        return agent

    def children(self, parent_id: str) -> list[Agent]:
        return list(self._children[parent_id])

    @cached_property
    def _workspaces(self):
        return {ws.id: ws for ws in super().find_workspaces()}

    def find_workspaces(self, repo_root: str | None = None) -> list[Workspace]:
        # Folders compared as DB.find_workspaces does: by paths.key, so on Windows every
        # spelling of the repo (git's C:/..., a lower-case drive) finds its workspaces.
        key = paths.key(repo_root) if repo_root else None
        return [ws for ws in self._workspaces.values() if not key or paths.key(ws.repo_root) == key]

    def get_workspace(self, workspace_id: str) -> Workspace | None:
        return self._workspaces.get(workspace_id)

    @cached_property
    def _repos(self):
        return super().session_repos()

    def session_repos(self, root_id: str | None = None) -> list[SessionRepo]:
        return [r for r in self._repos if not root_id or r.root_id == root_id]

    @cached_property
    def _milestones(self):
        return dict(self.conn.execute("SELECT agent_id, title FROM agent_milestones"))

    def agent_milestone(self, agent_id: str) -> str | None:
        return self._milestones.get(agent_id)

    @cached_property
    def _launch_models(self):
        return dict(self.conn.execute("SELECT agent_id, model FROM agent_launch_models"))

    def agent_launch_model(self, agent_id: str) -> str | None:
        return self._launch_models.get(agent_id)

    @cached_property
    def _messages(self):
        return {r[0]: (r[1], r[2]) for r in self.conn.execute(
            "SELECT agent_id, SUM(COALESCE(held,0)=0), SUM(held=1) FROM inbox "
            "WHERE delivered_at IS NULL GROUP BY agent_id")}

    def pending_count(self, agent_id: str) -> int:
        return self._messages.get(agent_id, (0, 0))[0]

    def unread_count(self, agent_id: str) -> int:
        return self._messages.get(agent_id, (0, 0))[1] or 0

    @cached_property
    def _marks(self):
        return {(agent_id, kind): value for agent_id, kind, value in self.conn.execute(
            "SELECT agent_id, kind, value FROM agent_marks WHERE kind IN (?, ?)", _BATCHED_MARKS)}

    def mark(self, agent_id: str, kind: str) -> str | None:
        if kind in _BATCHED_MARKS:
            return self._marks.get((agent_id, kind))
        return super().mark(agent_id, kind)

    def set_mark(self, agent_id: str, kind: str, value: str | None) -> None:
        self.writer.set_mark(agent_id, kind, value)
        if kind in _BATCHED_MARKS:
            self.__dict__.pop("_marks", None)

    @cached_property
    def _hook_requests(self) -> dict[str, sqlite3.Row]:
        # DB.hook_permission_request's order reversed, so the one it picks is the one kept.
        return {r["agent_id"]: r for r in self.conn.execute(
            "SELECT * FROM permission_requests WHERE channel IN ('hook', 'supervisor') "
            "ORDER BY created_at, tool_use_id DESC")}

    def hook_permission_request(self, agent_id: str) -> sqlite3.Row | None:
        return self._hook_requests.get(agent_id)

    @cached_property
    def _reviews(self):
        rows = defaultdict(list)
        for r in self.conn.execute(
                "SELECT * FROM reviews WHERE id IN (SELECT MAX(id) FROM reviews "
                "GROUP BY workspace_id, sha, reviewer_id) ORDER BY id"):
            review = _load(Review, r)
            rows[review.workspace_id].append(review)
        return rows

    def last_review(self, workspace_id: str) -> Review | None:
        rows = self._reviews[workspace_id]
        return rows[-1] if rows else None

    def reviews_at(self, workspace_id: str, sha: str) -> list[Review]:
        return [r for r in self._reviews[workspace_id] if r.sha == sha]

    @cached_property
    def _merges(self):
        return dict(self.conn.execute("SELECT workspace_id, sha FROM merges"))

    def merged_sha(self, workspace_id: str) -> str | None:
        return self._merges.get(workspace_id)

    _usage_paths: frozenset[str] = frozenset()
    _usage: dict = {}
    found_transcripts: dict[str, list[Path]] = {}

    def prepare_usage(self, shown: list[Agent]) -> None:
        """Find the transcripts (a Codex rollout, subagents' too) of the
        agents this rendering shows, listing Codex's folders once for all of
        them, and read their usage rows in one query by key. ``usage_cache``
        keeps a row for every transcript ever summed (10k+ on a long-lived
        install): loading it whole made the rendering step through every row,
        and the sqlite module lets go of the GIL at each step. In the daemon,
        beside its busy sweep and poll threads, getting it back each time made
        a 15 ms load take seconds."""
        rollouts: usage.Rollouts | None = None
        found: dict[str, list[Path]] = {}
        for a in shown:
            try:
                if rollouts is None and a.provider == "codex":
                    rollouts = usage.Rollouts(usage._codex_sessions())
                found[a.id] = usage.agent_transcripts(self, a, rollouts=rollouts)
            except Exception:  # noqa: BLE001 - agent_usage looks again, and says what is wrong
                continue
        self.found_transcripts = found
        paths = sorted({str(p) for files in found.values() for p in files})
        self._usage_paths = frozenset(paths)
        self._usage = {r["path"]: r for r in self.conn.execute(
            "SELECT * FROM usage_cache WHERE path IN (SELECT value FROM json_each(?))",
            (json.dumps(paths),))} if paths else {}

    def get_usage_cache(self, path: str):
        if path in self._usage_paths:
            return self._usage.get(path)
        # Another file: its own row, by key.
        return super().get_usage_cache(path)

    @cached_property
    def _autopilots(self):
        rows = self.conn.execute(
            "SELECT a.*, d.offer AS doc_offer, d.goal_at AS doc_goal_at, s.summary AS goal_summary "
            "FROM autopilot a LEFT JOIN goal_doc_requests d ON d.root_id=a.root_id "
            "LEFT JOIN goal_summaries s ON s.root_id=a.root_id")
        result = {}
        for row in rows:
            ap = _load(Autopilot, row)
            ap.enabled = 1
            ap.plan_offer, ap.offer_goal_at = row["doc_offer"], row["doc_goal_at"]
            ap.summary = row["goal_summary"]
            result[ap.root_id] = ap
        return result

    def get_autopilot(self, root_id: str) -> Autopilot | None:
        return self._autopilots.get(root_id)

    @cached_property
    def _agent_waits(self) -> dict[tuple[str, str], AgentWait]:
        return {(w.agent_id, w.kind): w for w in super().list_agent_waits()}

    def get_agent_wait(self, agent_id: str, kind: str | None = None) -> AgentWait | None:
        if kind is None:
            if wait := self._agent_waits.get((agent_id, "background")):
                return wait
            kind = "declared"
        if wait := self._agent_waits.get((agent_id, kind)):
            return wait
        if kind == "declared" and (ap := self.get_autopilot(agent_id)) and ap.external_wait:
            return super().get_agent_wait(agent_id, kind)
        return None

    def list_agent_waits(self) -> list[AgentWait]:
        return list(self._agent_waits.values())

    def prepare_autopilots(self, root_ids: set[str]) -> None:
        """Backfill legacy rows only for roots this rendering will look up."""
        missing = [root_id for root_id in root_ids if root_id not in self._autopilots
                   and (root := self.get_agent(root_id)) and root.parent_id is None
                   and root.mode == "interactive" and root.status not in ("paused", "done")]
        if missing:
            self.writer.conn.execute(
                "INSERT OR IGNORE INTO autopilot (root_id, enabled, created_at) "
                "SELECT id, 1, ? FROM agents WHERE id IN (SELECT value FROM json_each(?)) "
                "AND parent_id IS NULL AND mode='interactive' AND status NOT IN ('paused', 'done')",
                (time.time(), json.dumps(missing)))
            del self._autopilots
