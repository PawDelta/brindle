"""SQLite state shared by the CLI, hook handlers, and every agent's MCP server.

Several processes touch the database at once (one MCP server per agent plus
hook invocations), so it runs in WAL mode and every write is a short
transaction.
"""

from __future__ import annotations

import functools
import json
import math
import os
import re
import shlex
import signal
import sqlite3
import threading
import time
import uuid
import weakref
from collections.abc import Iterable
from contextlib import ExitStack, closing, contextmanager, nullcontext
from dataclasses import dataclass, field, fields
from pathlib import Path
from typing import Callable, Iterator

from brindle import bus, filelock, paths
from brindle.config import db_path, set_user, user_settings
from brindle.milestone_carry import after_push_marks, restore_after_push_marks
from brindle.redact import mask

# Claude Code's own subagents (native_subagents table, see below). A crash
# can skip SubagentStop, so a subagent still "running" past this age is
# treated as crashed: view.py hides it from the sidebar, and
# start_native_subagent prunes it here. view.py's own NATIVE_SUBAGENT_LINGER
# (how long a *finished* one keeps showing "done") sits next to this concern
# but is a display-only choice, so it stays in view.py.
NATIVE_SUBAGENT_STALE = 2 * 3600
# Ended rows are dropped from the table entirely after this long.
NATIVE_SUBAGENT_PRUNE_AFTER = 3600

# SQLite user_version: 0 identifies databases written before version tracking.
# Bump for incompatible SCHEMA or _migrate changes so older engines refuse the result.
# Additive tables stay compatible with installed helpers launched from worktrees.
SCHEMA_VERSION = 1

_KEPT_VISUAL_VERSIONS_SCHEMA = """
CREATE TABLE IF NOT EXISTS kept_visual_versions (
    visual_id TEXT NOT NULL REFERENCES kept_visuals(id) ON DELETE CASCADE,
    rev INTEGER NOT NULL,
    at REAL,
    by TEXT,
    saved INTEGER NOT NULL,
    checksum TEXT,
    payload TEXT,
    PRIMARY KEY (visual_id, rev)
);
"""

_PLAN_SHARE_REVS_TRIGGERS = (
    """CREATE TRIGGER IF NOT EXISTS plan_share_revs_insert AFTER INSERT ON plan_shares
WHEN NEW.doc_id IS NOT NULL AND NEW.remote_rev > 0 AND NEW.local_rev > 0
BEGIN
    INSERT INTO plan_share_revs (plan_id, doc_id, local_rev, remote_rev)
    VALUES (NEW.plan_id, NEW.doc_id, NEW.local_rev, NEW.remote_rev)
    ON CONFLICT (plan_id, doc_id, local_rev) DO UPDATE SET remote_rev = excluded.remote_rev
     WHERE plan_share_revs.version IS NULL;
END""",
    """CREATE TRIGGER IF NOT EXISTS plan_share_revs_update AFTER UPDATE OF doc_id, remote_rev, local_rev ON plan_shares
BEGIN
    DELETE FROM plan_share_revs WHERE plan_id = OLD.plan_id AND doc_id IS NOT NEW.doc_id;
    INSERT INTO plan_share_revs (plan_id, doc_id, local_rev, remote_rev)
    SELECT OLD.plan_id, OLD.doc_id, OLD.local_rev, OLD.remote_rev
     WHERE OLD.doc_id IS NOT NULL AND OLD.doc_id IS NEW.doc_id AND OLD.remote_rev > 0 AND OLD.local_rev > 0
    ON CONFLICT (plan_id, doc_id, local_rev) DO NOTHING;
    INSERT INTO plan_share_revs (plan_id, doc_id, local_rev, remote_rev)
    SELECT NEW.plan_id, NEW.doc_id, NEW.local_rev, NEW.remote_rev
     WHERE NEW.doc_id IS NOT NULL AND NEW.remote_rev > 0 AND NEW.local_rev > 0
    ON CONFLICT (plan_id, doc_id, local_rev) DO UPDATE SET remote_rev = excluded.remote_rev
     WHERE plan_share_revs.version IS NULL;
END""",
)

_REPO_MODEL_GRANTS_SCHEMA = """
CREATE TABLE IF NOT EXISTS repo_model_grants (
    repo_root TEXT NOT NULL,
    profile TEXT NOT NULL,
    owner TEXT NOT NULL,
    granted INTEGER NOT NULL,
    said_at REAL NOT NULL,
    -- '' for every session of repo_root; else the one session it was said in, with repo_root ''.
    root_id TEXT NOT NULL DEFAULT '',
    PRIMARY KEY (repo_root, root_id, profile, owner)
);
"""

SCHEMA = """
CREATE TABLE IF NOT EXISTS workspaces (
    id TEXT PRIMARY KEY,
    repo_root TEXT NOT NULL,
    name TEXT NOT NULL,
    kind TEXT NOT NULL,            -- 'worktree' (brindle-managed) or 'main' (existing checkout)
    branch TEXT NOT NULL,
    base_branch TEXT,
    path TEXT NOT NULL,
    port_base INTEGER,
    tmux_session TEXT NOT NULL,
    created_at REAL NOT NULL,
    session_root TEXT,
    UNIQUE (repo_root, name)
);
-- A suggested review cap is announced once for the branch's workspace,
-- including when a replacement worker starts immediately or from the queue.
CREATE TABLE IF NOT EXISTS review_cap_notices (
    workspace_id TEXT PRIMARY KEY REFERENCES workspaces(id) ON DELETE CASCADE
);
CREATE TABLE IF NOT EXISTS review_stall_notices (
    workspace_id TEXT PRIMARY KEY REFERENCES workspaces(id) ON DELETE CASCADE
);
CREATE TABLE IF NOT EXISTS memory_index_asks (
    path TEXT PRIMARY KEY,
    asked_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS agents (
    id TEXT PRIMARY KEY,
    workspace_id TEXT NOT NULL REFERENCES workspaces(id) ON DELETE CASCADE,
    profile TEXT NOT NULL,
    provider TEXT NOT NULL,
    parent_id TEXT,
    mode TEXT NOT NULL,            -- 'interactive', 'handoff', or 'assign'
    status TEXT NOT NULL,
    tmux_window TEXT NOT NULL,
    result TEXT,
    created_at REAL NOT NULL,
    status_since REAL,             -- when status last changed
    task TEXT,                     -- the prompt it was started with (for resuming)
    session_ref TEXT,              -- the CLI's own session id (claude --resume)
    stop_blocked INTEGER,          -- brindle's Stop hook just kept it going (for CLIs that don't say)
    headless INTEGER,              -- runs `claude -p` turn by turn (agents.run_headless)
    transcript_path TEXT,          -- Claude Code's own JSONL transcript for session_ref (brindle.usage)
    done_when TEXT,                -- the finish line it was given, if any (for review context)
    dismissed_at REAL,             -- closed from the sidebar (`brindle close`): hidden there for good
    inbox_socket TEXT,             -- Claude Code's inbox for this session (brindle.inbox)
    inbox_token TEXT,
    pipeline TEXT,                 -- a worker's branch in brindle's hands: 'reviewing' or 'fixing'
    pipeline_rounds INTEGER,
    stuck_noted REAL,              -- status_since of the 'waiting' spell its supervisor was told about (brindle.cull)
    review_sha TEXT,               -- the commit a reviewer was started on (agents.request_review)
    unreported_noted INTEGER,      -- its supervisor was told it stopped without reporting (agents.tell_parent_unreported)
    stop_reminded_at REAL,         -- a Stop last reminded it of unread mail (DB.claim_stop_reminder)
    tmux_server TEXT,              -- the private tmux server (BRINDLE_TMUX_SOCKET) its window is on; NULL: the default server
    reopened_at REAL,              -- when a dead reviewer's session was reopened once (pipeline.on_reviewer_unreported)
    hooks_off TEXT,                -- why its CLI runs none of brindle's hooks, shown on its sidebar row (agents.screen_status)
    reviewing_since REAL,          -- when its last report put its branch in review (pipeline.on_report)
    review_restarted REAL,         -- the wait in review whose dead check run was started again (pipeline.restart_review)
    merge_failed TEXT,             -- why the pipeline couldn't merge its approved branch (pipeline.review_state)
    config_home TEXT,              -- the CLI config home it runs with, decided once at spawn (provider_homes): '' the person's own
    review_slot TEXT,              -- the review claim slot a reviewer was started in (gates.standing_reviews)
    failed_why TEXT,               -- why its status is 'failed': auth | model | delivery (service.inbox)
    name TEXT                      -- a session root's name, given by the person (POST /sessions/{root}/rename)
);
-- The milestone current when a worker was assigned (agents.spawn). A table of
-- its own: released tables never gain columns (see session_repo_branches).
CREATE TABLE IF NOT EXISTS agent_milestones (
    agent_id TEXT PRIMARY KEY REFERENCES agents(id) ON DELETE CASCADE,
    title TEXT NOT NULL
);
-- Optional role layer composed onto agents.profile. Released tables stay unchanged.
CREATE TABLE IF NOT EXISTS agent_roles (
    agent_id TEXT PRIMARY KEY REFERENCES agents(id) ON DELETE CASCADE,
    agent TEXT
);
CREATE TABLE IF NOT EXISTS agent_launch_models (
    agent_id TEXT PRIMARY KEY REFERENCES agents(id) ON DELETE CASCADE,
    model TEXT
);
-- The goal milestone a queued task's worker is assigned to (assign/handoff's milestone); a table of its
-- own so no released table gains a column.
CREATE TABLE IF NOT EXISTS task_milestones (
    task_id TEXT PRIMARY KEY,
    title TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS inbox (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    agent_id TEXT NOT NULL REFERENCES agents(id) ON DELETE CASCADE,
    sender_id TEXT,
    body TEXT NOT NULL,
    created_at REAL NOT NULL,
    delivered_at REAL,
    held INTEGER,                  -- 1: a pull-mode message, read with read_messages instead of being delivered
    noticed_at REAL,               -- when a "new messages" notice covering it went out
    supervisor_context INTEGER     -- authenticated before a handover changed the recipient's ancestry
);
-- The messages whose sender knows the body carries all of the person's answer.
CREATE TABLE IF NOT EXISTS inbox_answer_complete (
    message_id INTEGER PRIMARY KEY REFERENCES inbox(id) ON DELETE CASCADE
);
-- A worker's report to its supervisor, or the pipeline's merge note that carries it: that worker
-- as it was then, kept because merging removes its worktree, and the worker's row with it,
-- before its supervisor may read it (supervisor._credit).
CREATE TABLE IF NOT EXISTS inbox_workers (
    message_id INTEGER PRIMARY KEY REFERENCES inbox(id) ON DELETE CASCADE,
    profile TEXT NOT NULL,
    branch TEXT NOT NULL,
    seconds REAL NOT NULL          -- from its start to its report
);
-- The person's message, generated by brindle for them (a visual's answer), that must not close
-- the person's other open visual prompts when its recipient reads it (send_message fold_visuals).
CREATE TABLE IF NOT EXISTS inbox_unfolded (
    message_id INTEGER PRIMARY KEY REFERENCES inbox(id) ON DELETE CASCADE
);
-- Accepting an offer queues the supervisor's question on the person's behalf.
-- Unlike a visual answer it carries no new chat input.
CREATE TABLE IF NOT EXISTS inbox_visual_offers (
    message_id INTEGER PRIMARY KEY REFERENCES inbox(id) ON DELETE CASCADE
);
-- Autopilot: one row per session (keyed by its supervisor) that has it on.
CREATE TABLE IF NOT EXISTS autopilot (
    root_id TEXT PRIMARY KEY REFERENCES agents(id) ON DELETE CASCADE,
    enabled INTEGER NOT NULL DEFAULT 1,
    goal TEXT,                     -- NULL until the user says what we're building
    detail TEXT,
    state TEXT NOT NULL DEFAULT 'running',  -- running | blocked | stalled | usage_paused | auditing | done
    note TEXT,                     -- why it's blocked or stalled
    progress INTEGER NOT NULL DEFAULT 0,    -- bumped whenever real progress happens
    nudges INTEGER NOT NULL DEFAULT 0,      -- "keep going" nudges since the last progress
    nudged_at INTEGER,             -- the progress count at the last nudge
    checking_since REAL,           -- a milestone check is running in the background
    usage_resets_at REAL,          -- when state is usage_paused: the usage window's reset time
    usage_paused_ids TEXT,         -- JSON list of the workers stopped for usage
    created_at REAL NOT NULL,
    goals_file TEXT,               -- the goals.md the goal was loaded from; milestone status is synced back to it
    goal_sha TEXT,                 -- the checkout's HEAD when the goal was set: the completion audit reviews from here
    auditor_id TEXT,               -- the reviewer auditing the finished goal (state 'auditing')
    audit_sha TEXT,                -- the commit the last completion audit judged
    audit_ok INTEGER,              -- its verdict: 1 approved, 0 gaps found
    audit_history TEXT,            -- persistent audit notes and prior accepted decisions
    question TEXT,                 -- the supervisor's open need_user question (held while note matches)
    nudged_time REAL,              -- when the last nudge was sent
    proposal TEXT,                 -- JSON: checks awaiting the user's answer in brindle's dialog
    external_wait TEXT             -- JSON {pid, until, path, note}: an outside job
);
CREATE TABLE IF NOT EXISTS milestones (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    root_id TEXT NOT NULL REFERENCES autopilot(root_id) ON DELETE CASCADE,
    position INTEGER NOT NULL,
    title TEXT NOT NULL,
    check_cmd TEXT,                -- brindle runs this itself; exit 0 means done
    detail TEXT,
    status TEXT NOT NULL DEFAULT 'pending', -- pending | passed | failed
    checked_at REAL,
    output TEXT,                   -- the tail of the last check's output
    checked_sha TEXT,              -- the checkout's HEAD when it was last checked
    passed_sha TEXT,               -- the checkout's HEAD when it last passed
    profile TEXT,                  -- default worker profile for assign
    repo TEXT,                     -- alias of the attached repo the check runs in (brindle.repos); NULL: the session's own
    state TEXT,                    -- last check: passed | not_done | regressed | failed (couldn't run); NULL: never checked
    state_why TEXT,                -- for failed: why the check couldn't run
    ever_passed INTEGER            -- 1 once any check passed (kept through later failures)
);
-- The phase a milestone sits in, when its goal names phases (goals.md `phase:`,
-- set_goal's "phase"). A table of its own, not a column of milestones: released
-- tables never gain columns (see session_repo_branches below).
CREATE TABLE IF NOT EXISTS milestone_phases (
    milestone_id INTEGER PRIMARY KEY REFERENCES milestones(id) ON DELETE CASCADE,
    phase TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS milestone_kinds (   -- its own table: released brindle reads milestones
    milestone_id INTEGER PRIMARY KEY REFERENCES milestones(id) ON DELETE CASCADE,
    kind TEXT NOT NULL             -- 'small_fix': a fast-path fix's row, done when its branch merges
);
CREATE TABLE IF NOT EXISTS phase_landings (
    root_id TEXT NOT NULL REFERENCES autopilot(root_id) ON DELETE CASCADE,
    phase TEXT NOT NULL,           -- empty for a goal without phases
    notified_at REAL,
    pending INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (root_id, phase)
);
-- A completed goal phase brindle lands itself while later milestones remain
-- (autopilot.phase_landing; routes_actions.land_phase_prs opens the session PR
-- or pushes to the open one). sha: the commit the phase's milestone checks
-- passed on, the one pushed (never the branch's tip). state: pending | pushed |
-- refused | skipped | failed; why: what refused or failed it.
CREATE TABLE IF NOT EXISTS phase_prs (
    root_id TEXT NOT NULL REFERENCES autopilot(root_id) ON DELETE CASCADE,
    phase TEXT NOT NULL,
    sha TEXT NOT NULL,
    state TEXT NOT NULL DEFAULT 'pending',
    why TEXT,
    PRIMARY KEY (root_id, phase)
);
-- A deleted session's goal (its autopilot row, milestones with their results,
-- and its goal file's text), kept when its agents row goes: the cascade from
-- agents would otherwise wipe them. A session started again on the branch
-- takes it back (autopilot.restore_archived_goal). No foreign keys, so it
-- outlives the rows it was copied from. goal: JSON; tip: the branch's commit
-- when it was archived; branch_mark: the branch's lifecycle token, kept in
-- its git config (which a branch made again under its name doesn't have);
-- restored_by: the session that took it back. Never evicted.
CREATE TABLE IF NOT EXISTS goal_archives (
    root_id TEXT PRIMARY KEY,
    repo_root TEXT,
    branch TEXT,
    tip TEXT,
    branch_mark TEXT,
    archived_at REAL NOT NULL,
    goal TEXT NOT NULL,
    goals_text TEXT,
    restored_by TEXT,
    restored_at REAL
);
CREATE INDEX IF NOT EXISTS goal_archives_branch ON goal_archives(repo_root, branch);
-- Short goal labels live outside the released autopilot table.
CREATE TABLE IF NOT EXISTS goal_summaries (
    root_id TEXT PRIMARY KEY REFERENCES autopilot(root_id) ON DELETE CASCADE,
    summary TEXT NOT NULL
);
-- A worker can ask through the session's supervisor. Keep that attribution outside the released table.
CREATE TABLE IF NOT EXISTS inbox_question_askers (
    root_id TEXT PRIMARY KEY REFERENCES autopilot(root_id) ON DELETE CASCADE,
    asked_by TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS inbox_question_times (
    root_id TEXT PRIMARY KEY REFERENCES autopilot(root_id) ON DELETE CASCADE,
    generation INTEGER NOT NULL,
    asked_at REAL NOT NULL
);
-- brindle's per-goal offer to plan first, outside the released autopilot table
-- (requested: the retired analysis-doc request, kept for compatibility).
CREATE TABLE IF NOT EXISTS goal_doc_requests (
    root_id TEXT PRIMARY KEY REFERENCES autopilot(root_id) ON DELETE CASCADE,
    requested INTEGER NOT NULL,
    offer TEXT,                 -- brindle's one-time offer to plan first: plan:open:<id> | plan:accepted | plan:planned | plan:dismissed
                                -- (open:<id> | accepted | dismissed: the retired analysis-doc offer; inert)
    goal_at REAL                -- when this goal began: only workers assigned since count toward its offer
);
-- brindle's offer to move an out-of-quota supervisor to another provider, and
-- back once the original provider's limit resets (brindle.provider_switch).
-- One open offer per session root; the person's Switch claims it (open ->
-- switching) in one UPDATE, so a second press finds it taken.
CREATE TABLE IF NOT EXISTS provider_switches (
    id TEXT PRIMARY KEY,
    root_id TEXT NOT NULL REFERENCES agents(id) ON DELETE CASCADE,  -- the supervisor the offer is for
    kind TEXT NOT NULL,          -- switch | back
    from_provider TEXT NOT NULL, -- the root's provider when offered
    to_provider TEXT NOT NULL,   -- where Switch moves it
    state TEXT NOT NULL,         -- open | switching | done | dismissed | failed | withdrawn
    limited_until REAL,          -- when from_provider's limit lifts (switch); when it lifted (back)
    new_root_id TEXT,            -- the supervisor on to_provider (done), or one launched and still to stop (failed)
    back_of TEXT,                -- a back offer: the switch it undoes
    pause_pending TEXT,          -- the pane of the supervisor whose stop is owed (provider_switch.settle): done, the
                                 -- old one's; before that, the one new_root_id was launched in. '' when a switch
                                 -- that launched nothing still owes the session its held queue
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS provider_switches_open ON provider_switches(root_id)
    WHERE state IN ('open', 'switching');
-- A worker whose provider ran out mid-task, and what brindle did about it
-- (brindle.handover): one row per stop, claimed by one INSERT so a second
-- trigger of the same stop (the hook and a sweep) starts nothing.
CREATE TABLE IF NOT EXISTS handovers (
    id TEXT PRIMARY KEY,
    chain TEXT NOT NULL,         -- the task's first worker: every hop of one task shares it
    from_agent TEXT NOT NULL,    -- the worker that stopped
    stop TEXT NOT NULL,          -- which stop of it (agents.api_error_stop), never changed
    at_stop TEXT NOT NULL,       -- the stop the worker must still be at for brindle to act on it
    from_profile TEXT NOT NULL,
    to_profile TEXT,             -- the replacement picked (or offered on the Inbox card)
    to_agent TEXT,               -- the replacement, once started
    launch TEXT,                 -- the replacement's brief (sha256), recorded before it launches
    state TEXT NOT NULL,         -- claimed | parked | asking | held | started | resumed | stopped | released | failed
    snapshot INTEGER,            -- the turn snapshot taken at the stop
    until_ts REAL,               -- when from_agent's provider is back, where known
    claimed_at REAL,             -- when a process last took the row to act on it
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL,
    detail TEXT,                 -- what brindle did, as its supervisor was told
    UNIQUE (from_agent, stop)
);
CREATE INDEX IF NOT EXISTS handovers_chain ON handovers(chain);

CREATE TABLE IF NOT EXISTS session_provider_pins (
    agent_id TEXT PRIMARY KEY REFERENCES agents(id) ON DELETE CASCADE,
    provider TEXT NOT NULL
);
-- One manual claim per source supervisor. The successor can claim another move.
CREATE TABLE IF NOT EXISTS session_switches (
    root_id TEXT PRIMARY KEY REFERENCES agents(id) ON DELETE CASCADE,
    to_provider TEXT NOT NULL,
    state TEXT NOT NULL,
    new_root_id TEXT,
    workers_moved INTEGER,
    pending_pause TEXT,
    source_owner TEXT,
    paid_workers TEXT NOT NULL DEFAULT '[]',
    created_at REAL NOT NULL
);
-- Repos attached to a session (brindle Pro multi_repo; see brindle.repos):
-- assign/handoff may put workers there by alias.
CREATE TABLE IF NOT EXISTS session_repos (
    root_id TEXT NOT NULL REFERENCES agents(id) ON DELETE CASCADE,
    alias TEXT NOT NULL,
    repo_root TEXT NOT NULL,
    added_at REAL NOT NULL,
    PRIMARY KEY (root_id, alias)
);
-- The session's own branch in an attached repo, its workers' merge target. A
-- table of its own, not a column of session_repos: an older brindle refuses
-- its MCP tools when a table it declares has columns it doesn't (see
-- migrated_by_newer), so released tables never gain columns.
CREATE TABLE IF NOT EXISTS session_repo_branches (
    root_id TEXT NOT NULL,
    alias TEXT NOT NULL,
    branch TEXT NOT NULL,
    PRIMARY KEY (root_id, alias),
    FOREIGN KEY (root_id, alias) REFERENCES session_repos(root_id, alias) ON DELETE CASCADE
);
-- One-shot notices about a task (kind 'wait': its supervisor was told it waits
-- long for room). A table of its own, not a column of tasks: see above.
CREATE TABLE IF NOT EXISTS task_notes (
    task_id TEXT NOT NULL,
    kind TEXT NOT NULL,
    noted REAL NOT NULL,
    PRIMARY KEY (task_id, kind)
);
-- Per-agent marks kept apart from agents (a released table gains no column):
-- kind 'commits' is what its supervisor was told had unreported commits
-- (cull.note_unreported_commits).
CREATE TABLE IF NOT EXISTS agent_marks (
    agent_id TEXT NOT NULL,
    kind TEXT NOT NULL,
    value TEXT NOT NULL,
    PRIMARY KEY (agent_id, kind)
);
-- An agent stopped for a provider cause (brindle.limit_report.park), which
-- the learner never counts against its model. ``cause`` (limit | rate_limited
-- | signed_out | provider_error | not_installed) stands while it is parked;
-- ``parked_seconds`` is the time parked in spells already over, the open
-- spell's from ``parked_since``. The agent's next start of work (the trigger
-- below, whichever path sets it) ends the spell and clears the cause. A table
-- of its own: a released table gains no column (the brief's agents.stop_cause).
CREATE TABLE IF NOT EXISTS agent_stops (
    agent_id TEXT PRIMARY KEY REFERENCES agents(id) ON DELETE CASCADE,
    cause TEXT,
    parked_since REAL,
    parked_seconds REAL NOT NULL DEFAULT 0
);
CREATE TRIGGER IF NOT EXISTS agent_stops_unpark AFTER UPDATE OF status ON agents
WHEN NEW.status IN ('starting', 'processing') AND NEW.status IS NOT OLD.status
BEGIN
    UPDATE agent_stops
       SET parked_seconds = parked_seconds
               + MAX(0, COALESCE(NEW.status_since, parked_since) - parked_since),
           parked_since = NULL, cause = NULL
     WHERE agent_id = NEW.id AND parked_since IS NOT NULL;
END;
-- A task that took over from a worker stopped for a provider cause
-- (open_items.reassign): the profile it replaced and how many takeovers the
-- work has had, this one included. Its worker's merge sends them to the
-- learner. Keyed by task: the replaced worker's rows go with its retirement,
-- and the replacing worker doesn't exist yet when the takeover is prepared.
CREATE TABLE IF NOT EXISTS task_handovers (
    task_id TEXT PRIMARY KEY,
    handed_from TEXT NOT NULL,
    handovers INTEGER NOT NULL
);
-- A worker's question or stall its supervisor hasn't dealt with (brindle.open_items):
-- one row per worker, deleted when it closes. level: the notices sent past the
-- first. retiring_at: a sweep is taking the worker over.
CREATE TABLE IF NOT EXISTS open_items (
    worker_id TEXT PRIMARY KEY,
    supervisor_id TEXT NOT NULL,
    kind TEXT NOT NULL,            -- question | stalled
    detail TEXT NOT NULL,
    opened_at REAL NOT NULL,
    stop_at REAL NOT NULL,         -- the status_since of the stop it is about
    level INTEGER NOT NULL DEFAULT 0,
    retiring_at REAL
);
CREATE INDEX IF NOT EXISTS open_items_supervisor ON open_items(supervisor_id);
-- Every report_result call, from receipt to delivery (agents.report_result):
-- state received -> accepted (promoted into agents.result) -> delivered (the
-- supervisor's inbox row or the review's claim written in that same
-- transaction), or rejected (agents.result never touched), or superseded (by a
-- newer delivered report, or folded into canonical_id). Every transition is a
-- compare-and-set on the state; rows are never deleted. A report is (agent, summary digest, branch head once
-- read): the same summary at a new head is a new report.
CREATE TABLE IF NOT EXISTS report_outbox (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    agent_id TEXT NOT NULL,
    head TEXT,                     -- NULL until the branch head is read and bound (outbox_bind)
    digest TEXT NOT NULL,
    payload TEXT NOT NULL,
    is_first INTEGER NOT NULL,
    state TEXT NOT NULL,
    delivery TEXT,                 -- the inbox message or review claim delivering it (outbox_deliver)
    fallback TEXT,                 -- failed review start, pending durable supervisor delivery
    canonical_id INTEGER,          -- the row a consolidated receipt was folded into (outbox_bind)
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL,
    UNIQUE (agent_id, head, digest)
);
CREATE TABLE IF NOT EXISTS session_credentials (
    session_id TEXT NOT NULL,
    key TEXT NOT NULL,
    value TEXT NOT NULL,
    updated_at REAL NOT NULL,
    PRIMARY KEY (session_id, key)
);
-- What routing aims for in one session (brindle.routing_goal): JSON weights
-- {cost, speed, first_try}, set by the session's chip in the app.
CREATE TABLE IF NOT EXISTS session_routing_goals (
    root_id TEXT PRIMARY KEY REFERENCES agents(id) ON DELETE CASCADE,
    weights TEXT NOT NULL,
    updated_at REAL NOT NULL
);
-- A session only stores the off choice, bounded by the affected quota cycle.
CREATE TABLE IF NOT EXISTS session_token_saving_overrides (
    root_id TEXT NOT NULL REFERENCES agents(id) ON DELETE CASCADE,
    provider TEXT NOT NULL,
    scope TEXT NOT NULL,
    resets_at REAL NOT NULL,
    PRIMARY KEY (root_id, provider, scope, resets_at)
);
CREATE TRIGGER IF NOT EXISTS session_token_saving_clear_on_end
AFTER UPDATE OF status, dismissed_at ON agents
WHEN NEW.status = 'done' OR NEW.dismissed_at IS NOT NULL
BEGIN
    DELETE FROM session_token_saving_overrides WHERE root_id = NEW.id;
END;
-- A reviewer agent's verdict on a branch at one commit. A merge gate only
-- accepts an approval of the commit it is about to merge.
CREATE TABLE IF NOT EXISTS reviews (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    workspace_id TEXT NOT NULL REFERENCES workspaces(id) ON DELETE CASCADE,
    sha TEXT NOT NULL,
    reviewer_id TEXT,
    review_slot TEXT,
    reviewer_created_at REAL,
    approved INTEGER NOT NULL,
    summary TEXT,
    created_at REAL NOT NULL
);
-- The sidebar reads each workspace's latest review on every refresh (last_review).
CREATE INDEX IF NOT EXISTS reviews_workspace_id ON reviews(workspace_id, id);
-- The commit a workspace's branch was merged into its base at, so a repeated
-- merge of the same commit is a no-op (see pipeline.merge).
CREATE TABLE IF NOT EXISTS merges (
    workspace_id TEXT PRIMARY KEY REFERENCES workspaces(id) ON DELETE CASCADE,
    sha TEXT NOT NULL,
    merged_at REAL NOT NULL
);
-- A check command's PASSING result for one git tree in one repo, whichever
-- workspace (or the supervisor's checkout after a merge) it ran in: the same
-- tree is the same code. Written next to check_cache (see gates.run_checked).
CREATE TABLE IF NOT EXISTS check_tree_cache (
    repo_root TEXT NOT NULL,
    tree TEXT NOT NULL,
    command TEXT NOT NULL,
    ok INTEGER NOT NULL,
    output TEXT,
    created_at REAL NOT NULL,
    PRIMARY KEY (repo_root, tree, command)
);
-- A check command's PASSING result at one commit, so gates.run and
-- request_review don't re-run the same command against the same tree. Only
-- written when the tree was clean before and after the run (see
-- gates.run_checked); failures are never cached, so a flaky or broken check
-- always gets a fresh run. "Clean" is `git status --porcelain`, which does
-- not see changes to gitignored files, so a check whose result depends on
-- one of those isn't fully captured by this key.
CREATE TABLE IF NOT EXISTS check_cache (
    workspace_id TEXT NOT NULL REFERENCES workspaces(id) ON DELETE CASCADE,
    sha TEXT NOT NULL,
    command TEXT NOT NULL,
    ok INTEGER NOT NULL,
    output TEXT,                   -- the tail of the command's output
    created_at REAL NOT NULL,
    PRIMARY KEY (workspace_id, sha, command)
);
-- A workspace's last counted git status (view.snapshot's ahead/behind/dirty),
-- with the commits it was counted for: HEAD and the local and origin base
-- refs, as the git files named them. A fresh process (the daemon after a
-- restart) shows these while HEAD and both refs still name those commits,
-- instead of running git status for every workspace before its first answer.
CREATE TABLE IF NOT EXISTS git_counts (
    workspace_id TEXT PRIMARY KEY REFERENCES workspaces(id) ON DELETE CASCADE,
    base_branch TEXT NOT NULL,
    head TEXT NOT NULL,
    local_base TEXT,
    origin_base TEXT,
    ahead INTEGER NOT NULL,
    behind INTEGER NOT NULL,
    dirty INTEGER NOT NULL,
    counted_at REAL NOT NULL
);
-- The files two running branches were last reported to have both changed
-- (see tasks.conflict_forecast): the supervisor hears about a pair once, and
-- again only when more files join the overlap. Rows go with their workspaces.
CREATE TABLE IF NOT EXISTS conflict_notices (
    workspace_id TEXT NOT NULL REFERENCES workspaces(id) ON DELETE CASCADE,
    other_id TEXT NOT NULL REFERENCES workspaces(id) ON DELETE CASCADE,
    files TEXT NOT NULL,           -- JSON list
    created_at REAL NOT NULL,
    PRIMARY KEY (workspace_id, other_id)
);
-- How long a check command's last passing run took in a repo, so a run that
-- goes far past it can be reported to the supervisor (see gates.run_checked).
CREATE TABLE IF NOT EXISTS check_durations (
    repo_root TEXT NOT NULL,
    command TEXT NOT NULL,
    seconds REAL NOT NULL,
    updated_at REAL NOT NULL,
    PRIMARY KEY (repo_root, command)
);
-- The same, per branch: a branch's own last passing run is the baseline for
-- its slow-run warning (a 1-file branch's run says little about a 47-file one).
CREATE TABLE IF NOT EXISTS branch_check_durations (
    repo_root TEXT NOT NULL,
    branch TEXT NOT NULL,
    command TEXT NOT NULL,
    seconds REAL NOT NULL,
    updated_at REAL NOT NULL,
    PRIMARY KEY (repo_root, branch, command)
);
-- Claude Code's own built-in subagents (its Agent tool), reported by the
-- SubagentStart/SubagentStop hooks. Purely informational for the sidebar:
-- kept out of `agents` so they never affect message delivery, is_alive,
-- pause/resume, autopilot worker counts, list_agents, kill or retention.
CREATE TABLE IF NOT EXISTS native_subagents (
    id TEXT PRIMARY KEY,            -- Claude's agent_id
    parent_id TEXT REFERENCES agents(id) ON DELETE CASCADE,
    agent_type TEXT,
    started_at REAL,
    ended_at REAL
);
-- Incremental token-usage cache for one transcript JSONL file (a session's own,
-- or one of its subagents'), keyed by path so repeated reads only parse new
-- bytes. See brindle.usage.
CREATE TABLE IF NOT EXISTS usage_cache (
    path TEXT PRIMARY KEY,
    size INTEGER NOT NULL,          -- bytes already parsed
    inode INTEGER,                  -- st_ino when parsed; a new one means the file was replaced
    input_tokens INTEGER NOT NULL DEFAULT 0,
    output_tokens INTEGER NOT NULL DEFAULT 0,
    cache_read_tokens INTEGER NOT NULL DEFAULT 0,
    cache_creation_tokens INTEGER NOT NULL DEFAULT 0,
    model TEXT,
    last_message_id TEXT,           -- dedupes a message streamed across several lines
    updated_at REAL NOT NULL
);
-- Durable, append-only record of what agents did. Deliberately has no foreign
-- keys: session pruning (sessions.py) deletes agents (and cascades reviews and
-- milestones with them), but history must survive that. Capped per repo_root
-- instead (see brindle.history).
CREATE TABLE IF NOT EXISTS history (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    repo_root TEXT NOT NULL,
    ts REAL NOT NULL,
    kind TEXT NOT NULL,             -- worker_result | review | merge | check | milestone | permission
    agent_id TEXT,
    branch TEXT,
    profile TEXT,
    task TEXT,                      -- first ~300 chars of the task/summary
    result TEXT,                    -- trimmed result/verdict text
    tokens TEXT                     -- JSON usage since the agent's previous row, or NULL
);
CREATE INDEX IF NOT EXISTS history_repo_root_id ON history(repo_root, id);
-- Review findings that recur across tasks, grouped per repo and worker
-- profile (brindle Pro learned_rules; see brindle.learned_rules). A group is
-- 'forming' until it has recurred often enough to be suggested ('pending'),
-- then 'accepted' (written to .brindle/rules/learned.md) or 'rejected' (and
-- never proposed again). No foreign keys, like history: it outlives sessions.
CREATE TABLE IF NOT EXISTS learned_rules (
    repo_root TEXT NOT NULL,
    key TEXT NOT NULL,
    profile TEXT NOT NULL,          -- the worker profile whose reviews found it
    title TEXT NOT NULL,
    rule TEXT NOT NULL,             -- the rule's text for the agent's prompt
    checks TEXT,                    -- JSON {deny_patterns, deny_deps, require_tests_for}
    findings TEXT NOT NULL,         -- JSON list of history row ids
    branches TEXT NOT NULL,         -- JSON list of the distinct branches (tasks) they came from
    status TEXT NOT NULL,           -- forming | pending | accepted | rejected
    created_at REAL NOT NULL,
    decided_at REAL,
    PRIMARY KEY (repo_root, key)
);
-- The last history row the grouping step has seen, per repo.
CREATE TABLE IF NOT EXISTS learned_rules_mark (
    repo_root TEXT PRIMARY KEY,
    last_id INTEGER NOT NULL
);
-- What this machine still owes for a Team chat decision it asked the server to settle (a repository
-- rule written in a checkout, a Library item queued): written before the server is asked and removed
-- once done, so a stop or failed write between the two is finished by the person's next accept.
CREATE TABLE IF NOT EXISTS chat_decision_intents (
    org TEXT NOT NULL,
    owner TEXT NOT NULL,
    request TEXT NOT NULL,          -- the proposal's id
    body TEXT NOT NULL,             -- JSON {"attempt", "confirmed", "rule": {"repo", "text", "reviews"}?, "library": {...}?}
    PRIMARY KEY (org, owner, request)
);
-- The session (its topmost agent) each agent with history belonged to, kept
-- after the agent's row is gone (history.session_tokens). No foreign keys.
CREATE TABLE IF NOT EXISTS history_owner (
    agent_id TEXT PRIMARY KEY,
    root_id TEXT NOT NULL
);
-- Each agent's cumulative usage as of its latest history row, so the next row
-- stores only the difference and summing rows never double counts. Separate
-- from history so capping history doesn't lose it. transcript_path is the
-- transcript the mark was taken from: a different one now (e.g. after
-- /clear starts a new transcript) means the mark doesn't apply any more, so
-- the next row starts a fresh baseline instead of computing a bogus delta.
CREATE TABLE IF NOT EXISTS history_usage_mark (
    agent_id TEXT PRIMARY KEY,
    transcript_path TEXT,
    input_tokens INTEGER NOT NULL,
    output_tokens INTEGER NOT NULL,
    cache_read_tokens INTEGER NOT NULL,
    cache_creation_tokens INTEGER NOT NULL
);
-- The tokens of each agent's history rows that the per-repo cap has dropped, so
-- history.session_tokens never goes down. Its own table because a released
-- brindle refuses a history_usage_mark with another column.
CREATE TABLE IF NOT EXISTS history_carried (
    agent_id TEXT PRIMARY KEY,
    tokens INTEGER NOT NULL
);
-- A coordination task declared through assign/handoff: the files it expects
-- to touch and any earlier tasks (by agent id or branch name) that must be
-- merged first. Most tasks start right away and just get a 'started' row
-- here (so overlap checks on later tasks can see their files); one with
-- unmet dependencies gets a 'pending' row instead, with no worker yet, until
-- brindle.tasks.on_merged starts it. See brindle.tasks.
CREATE TABLE IF NOT EXISTS tasks (
    id TEXT PRIMARY KEY,
    repo_root TEXT NOT NULL,
    agent_id TEXT,                 -- the worker's agent id, once started
    caller_id TEXT,
    caller_ws_id TEXT NOT NULL,
    profile TEXT NOT NULL,
    task_text TEXT NOT NULL,
    mode TEXT NOT NULL,
    isolate INTEGER NOT NULL,
    branch TEXT,
    done_when TEXT,
    files TEXT,                    -- JSON list of globs this task expects to touch
    weight TEXT,                   -- light | medium | heavy, as the supervisor sized it
    depends_on TEXT,               -- JSON list of agent ids / branch names to wait on
    state TEXT NOT NULL,           -- pending | starting | started | merged | cancelled (see task_interruptions)
    created_at REAL NOT NULL,
    started_at REAL
);
CREATE INDEX IF NOT EXISTS tasks_repo_root ON tasks(repo_root);
CREATE INDEX IF NOT EXISTS tasks_state_created ON tasks(state, created_at);
-- Keep the chain when a replacement is itself cancelled. Requeueing either
-- id must find the same latest attempt, even across process restarts.
CREATE TABLE IF NOT EXISTS task_requeues (
    original_id TEXT PRIMARY KEY REFERENCES tasks(id) ON DELETE CASCADE,
    replacement_id TEXT UNIQUE NOT NULL REFERENCES tasks(id) ON DELETE CASCADE
);
-- A held launch lock proves a claim is still in progress. Older launchers
-- can still share this database and leave unmarked starting rows. A token
-- whose claim is over keeps its row, without the task, until its lock file
-- is deleted: a launcher killed in between leaves the file to the next sweep.
CREATE TABLE IF NOT EXISTS task_start_guards (
    token TEXT PRIMARY KEY,
    task_id TEXT UNIQUE REFERENCES tasks(id) ON DELETE SET NULL
);
CREATE TRIGGER IF NOT EXISTS task_start_released AFTER UPDATE OF state ON tasks
WHEN OLD.state='starting' AND NEW.state<>'starting'
BEGIN
    UPDATE task_start_guards SET task_id=NULL WHERE task_id=NEW.id;
END;
-- A launch cut off where a worker may be running. DB.get_task and list_tasks
-- report its task as 'interrupted', but the stored state stays 'starting':
-- older versions sharing this database count that as in flight, and would
-- dispatch the task again in a state they don't know. forced is kept here
-- meanwhile, as a stored one would hold the only forced-start slot.
CREATE TABLE IF NOT EXISTS task_interruptions (
    task_id TEXT PRIMARY KEY REFERENCES tasks(id) ON DELETE CASCADE,
    forced INTEGER
);
CREATE TRIGGER IF NOT EXISTS task_interruption_settled AFTER UPDATE OF state ON tasks
WHEN NEW.state<>'starting' AND EXISTS (SELECT 1 FROM task_interruptions WHERE task_id=NEW.id)
BEGIN
    UPDATE tasks SET forced=(SELECT forced FROM task_interruptions WHERE task_id=NEW.id) WHERE id=NEW.id;
    DELETE FROM task_interruptions WHERE task_id=NEW.id;
END;
-- A worker registered before delegate returns. A failed spawn that opened no
-- pane removes its agent and the link. An uncertain launch retains both.
CREATE TABLE IF NOT EXISTS task_launches (
    task_id TEXT PRIMARY KEY REFERENCES tasks(id) ON DELETE CASCADE,
    agent_id TEXT UNIQUE NOT NULL REFERENCES agents(id) ON DELETE CASCADE
);
CREATE TRIGGER IF NOT EXISTS task_launch_finished AFTER UPDATE OF state ON tasks
WHEN NEW.state='started'
BEGIN
    DELETE FROM task_launches WHERE task_id=NEW.id;
END;
-- A registered worker deleted before its launch was settled, by whichever
-- path or version deleted it, and whether its work had merged. It outlives
-- the link, which goes with the worker, until tasks.settle_ended_launches.
CREATE TABLE IF NOT EXISTS task_launch_ends (
    task_id TEXT PRIMARY KEY REFERENCES tasks(id) ON DELETE CASCADE,
    agent_id TEXT NOT NULL,
    merged INTEGER NOT NULL
);
-- The workspace's own trigger comes first: deleting it takes its merge record too.
CREATE TRIGGER IF NOT EXISTS workspaces_end_launches_before_delete BEFORE DELETE ON workspaces
BEGIN
    INSERT OR IGNORE INTO task_launch_ends (task_id, agent_id, merged)
    SELECT l.task_id, a.id, EXISTS (SELECT 1 FROM merges m WHERE m.workspace_id=a.workspace_id
                                    AND m.merged_at>=a.created_at AND m.sha<>'')
    FROM task_launches l JOIN agents a ON a.id=l.agent_id WHERE a.workspace_id=OLD.id;
END;
CREATE TRIGGER IF NOT EXISTS agents_end_launch_before_delete BEFORE DELETE ON agents
BEGIN
    INSERT OR IGNORE INTO task_launch_ends (task_id, agent_id, merged)
    SELECT task_id, OLD.id, EXISTS (SELECT 1 FROM merges m WHERE m.workspace_id=OLD.workspace_id
                                    AND m.merged_at>=OLD.created_at AND m.sha<>'')
    FROM task_launches WHERE agent_id=OLD.id;
END;
CREATE TRIGGER IF NOT EXISTS task_launch_end_settled AFTER UPDATE OF state ON tasks
WHEN NEW.state NOT IN ('starting', 'started')
BEGIN
    DELETE FROM task_launch_ends WHERE task_id=NEW.id;
END;
-- The next preflight consent presented for a queued worker. The payload
-- contains the action's launch context and fingerprint, never its key.
CREATE TABLE IF NOT EXISTS task_worker_consents (
    task_id TEXT PRIMARY KEY REFERENCES tasks(id) ON DELETE CASCADE,
    item TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS plan_tasks (
    plan_id TEXT NOT NULL REFERENCES plans(id) ON DELETE CASCADE,
    worker_id TEXT NOT NULL,
    task_id TEXT NOT NULL REFERENCES tasks(id) ON DELETE CASCADE,
    PRIMARY KEY (plan_id, worker_id)
);
CREATE TABLE IF NOT EXISTS plan_milestone_tasks (
    plan_id TEXT NOT NULL REFERENCES plans(id) ON DELETE CASCADE,
    worker_id TEXT NOT NULL,
    milestone_id INTEGER REFERENCES milestones(id) ON DELETE SET NULL,
    task_id TEXT NOT NULL REFERENCES tasks(id) ON DELETE CASCADE,
    PRIMARY KEY (plan_id, worker_id, task_id)
);
-- Completed worker checks are outcomes, not reusable passing-cache entries.
-- Task ownership keeps their evidence after the worker workspace is removed.
CREATE TABLE IF NOT EXISTS task_check_outcomes (
    task_id TEXT NOT NULL REFERENCES tasks(id) ON DELETE CASCADE,
    command TEXT NOT NULL,
    ok INTEGER NOT NULL,
    checked_at REAL NOT NULL,
    PRIMARY KEY (task_id, command)
);
-- A session's cloud login (brindle.login_pause), keyed by its root: when it
-- was last looked at, and while only the person can renew it (state
-- 'auth_paused'), what they run and how they were told. Back at 'ok', the
-- next lapse may tell them again.
CREATE TABLE IF NOT EXISTS login_state (
    root_id TEXT PRIMARY KEY REFERENCES agents(id) ON DELETE CASCADE,
    state TEXT NOT NULL DEFAULT 'ok',  -- ok | auth_paused
    checked_at REAL,               -- the last look ahead at its expiry
    agent_id TEXT,                 -- whose login lapsed: re-checked in its env
    refresh_cmd TEXT,
    expired_at REAL,
    noticed TEXT,                  -- how the person was told: chat | bar
    next_check REAL,               -- the next re-check while paused
    delay REAL,                    -- the backoff before it
    interrupted TEXT,              -- JSON list of agents whose turn brindle escaped while paused
    account TEXT                   -- who the lapsed login belonged to, when the CLI records it
);
-- The one `brindle watch --sidebar` pane per interactive session root (see
-- agents.sidebar_follow): its tmux pane id, so any session in that root's
-- tree can find and relocate it instead of starting a second one. Keyed by
-- root, not repo, so a second supervisor in the same repo gets its own.
CREATE TABLE IF NOT EXISTS sidebars (
    root_id TEXT PRIMARY KEY REFERENCES agents(id) ON DELETE CASCADE,
    pane TEXT NOT NULL,
    updated_at REAL NOT NULL
);
-- Pre-built worktrees (see pool.py): checked out on a placeholder branch at
-- the base branch's tip, with `copy` files and `setup` already applied, so
-- `create` can claim one instead of doing that work live. A claim keeps the
-- entry's path and port_base forever (never moved); it just renames the
-- branch. Never exposed as a workspace: find_workspaces/view.snapshot don't
-- touch this table.
CREATE TABLE IF NOT EXISTS pool_entries (
    path TEXT PRIMARY KEY,
    repo_root TEXT NOT NULL,
    base_branch TEXT NOT NULL,
    base_sha TEXT NOT NULL,
    branch TEXT NOT NULL,           -- the placeholder branch, e.g. brindle-pool/<token>
    fingerprint TEXT NOT NULL,      -- setup commands + lockfile contents at base_sha
    port_base INTEGER,              -- reserved for this entry so setup's env matches claim
    ready INTEGER NOT NULL DEFAULT 0,  -- 0 while fill_one is still building it
    created_at REAL NOT NULL
);
-- A pool entry is owned by this claim from atomic pool-row removal through
-- workspace registration. It is never left visible to sweep with no owner.
CREATE TABLE IF NOT EXISTS pool_claims (
    path TEXT PRIMARY KEY,
    claim_token TEXT NOT NULL UNIQUE,
    repo_root TEXT NOT NULL,
    base_branch TEXT NOT NULL,
    base_sha TEXT NOT NULL,
    branch TEXT NOT NULL,
    fingerprint TEXT NOT NULL,
    port_base INTEGER,
    target_branch TEXT,
    state TEXT NOT NULL,
    claimed_at REAL NOT NULL
);
-- A pool fill's most recent setup failure for a (repo, base), so fill()
-- backs off instead of retrying (and failing) every time something triggers
-- a refill. See pool.FAILURE_BACKOFF.
CREATE TABLE IF NOT EXISTS pool_failures (
    repo_root TEXT NOT NULL,
    base_branch TEXT NOT NULL,
    failed_at REAL NOT NULL,
    PRIMARY KEY (repo_root, base_branch)
);
-- A tool-permission request left to the person (see brindle.permissions):
-- the structured request, so the supervisor can be told exactly what's
-- pending, and so the tool's PostToolUse (the same tool and input) can count
-- as the person approving it. Cleared when the turn ends. While the daemon
-- holds it for the person's answer (channel 'hook': for the inbox to show;
-- 'supervisor' while the worker's supervisor answers it first, see brindle.permission_routing;
-- the answer itself goes through the daemon, brindle.daemon.holds), then the
-- CLI's own prompt has it ('prompt') or the hook took an answer ('answered').
-- ``tool_use_id`` is the request's id: brindle's own, not the CLI's.
CREATE TABLE IF NOT EXISTS permission_requests (
    agent_id TEXT NOT NULL REFERENCES agents(id) ON DELETE CASCADE,
    tool_use_id TEXT NOT NULL,
    request TEXT NOT NULL,          -- JSON of brindle.permissions.Request
    reason TEXT NOT NULL,           -- the policy's; '' when the policy is off
    created_at REAL NOT NULL,
    suggestions TEXT,               -- JSON: the CLI's own "always allow" updates
    channel TEXT,                   -- supervisor | hook | prompt | answered | terminal (CLI approval)
    -- what the person (or, supervisor_allow | supervisor_deny, the supervisor) answered:
    -- a record only, answers go through the daemon
    answer TEXT,
    hold_until REAL,                -- when the hook stops holding it for the app
    PRIMARY KEY (agent_id, tool_use_id)
);
-- History kept after permission_requests goes away (see brindle.permission_asks).
-- Each request left to the person or settled by a saved action has its own row.
-- The migration moves older policy decisions (asked=0) into daily counts.
CREATE TABLE IF NOT EXISTS permission_asks (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts REAL NOT NULL,
    repo_root TEXT NOT NULL DEFAULT '',
    agent_id TEXT NOT NULL,
    request_id TEXT,                -- the permission_requests row's tool_use_id (asks only)
    kind TEXT NOT NULL,
    summary TEXT NOT NULL,
    reason TEXT NOT NULL,
    asked INTEGER NOT NULL,
    -- policy | person | supervisor | saved_action, or how the hold ended unanswered (timeout,
    -- terminal, agent_exit, daemon_lost, unheld); NULL while the ask is pending
    resolved_by TEXT,
    outcome TEXT NOT NULL,          -- allow | deny | prompt (left to the CLI's own prompt) | none | pending
    wait_seconds REAL               -- NULL when the end of the person's wait wasn't seen
);
CREATE INDEX IF NOT EXISTS permission_asks_ts ON permission_asks(ts);
-- Finds policy rows an older hook wrote, for permission_asks.migrate_decisions.
CREATE INDEX IF NOT EXISTS permission_asks_policy ON permission_asks(ts) WHERE asked = 0;
-- One row per delegation: which profile brindle would have used without
-- learning, which it used, and how the task went (see brindle.savings). Local
-- only, and like history it has no foreign keys, so it survives session
-- pruning.
CREATE TABLE IF NOT EXISTS agent_doctor_acknowledgements (
    repo TEXT NOT NULL,
    scope TEXT NOT NULL,
    finding TEXT NOT NULL,
    PRIMARY KEY (repo, scope, finding)
);
CREATE TABLE IF NOT EXISTS routing_decisions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    repo_root TEXT NOT NULL,
    ts REAL NOT NULL,
    task_id TEXT,
    agent_id TEXT,                  -- the worker, once started
    weight TEXT,                    -- light | medium | heavy, or NULL
    baseline_profile TEXT NOT NULL, -- what brindle would have used without learning
    profile TEXT NOT NULL,          -- what it used
    learned INTEGER NOT NULL DEFAULT 0,        -- 1 when learning made the pick
    prior INTEGER NOT NULL DEFAULT 0,          -- 1 when that pick drew on other orgs' shared results
    review_rounds INTEGER NOT NULL DEFAULT 0,
    escalations INTEGER NOT NULL DEFAULT 0,
    outcome TEXT,                   -- merged | removed_unmerged, once it's over
    demoted_from TEXT,              -- the profile a budget moved this task off (brindle.budget)
    budget_state TEXT,              -- warned | over | stopped (brindle.budget.sweep)
    seeded_at REAL                  -- when `brindle learning seed` sent it to the hosted learner
);
CREATE INDEX IF NOT EXISTS routing_decisions_repo_root ON routing_decisions(repo_root, ts);
CREATE INDEX IF NOT EXISTS routing_decisions_agent ON routing_decisions(agent_id);
-- Keep the role layer with the historical decision, even after its worker is pruned.
-- Released tables never gain columns.
CREATE TABLE IF NOT EXISTS routing_decision_agents (
    decision_id INTEGER PRIMARY KEY REFERENCES routing_decisions(id) ON DELETE CASCADE,
    agent TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS launch_health (
    agent_id TEXT PRIMARY KEY REFERENCES agents(id) ON DELETE CASCADE,
    token TEXT NOT NULL DEFAULT '',
    pane TEXT NOT NULL,
    fingerprint TEXT NOT NULL,
    argv_task INTEGER NOT NULL DEFAULT 0,
    submitted_prompt TEXT NOT NULL DEFAULT '',
    delivered_at REAL,
    verifying INTEGER NOT NULL DEFAULT 0,
    delivery_lead TEXT,
    baseline TEXT NOT NULL DEFAULT '',
    outcome TEXT,
    launched_at REAL
);
-- A failed MCP connection gets one fresh reviewer per workspace/commit,
-- even after the original agent's record is removed.
CREATE TABLE IF NOT EXISTS review_mcp_retries (
    workspace_id TEXT NOT NULL REFERENCES workspaces(id) ON DELETE CASCADE,
    sha TEXT NOT NULL,
    PRIMARY KEY (workspace_id, sha)
);
-- A dead process gets one replacement for this commit, even after its row is removed.
CREATE TABLE IF NOT EXISTS review_death_restarts (
    workspace_id TEXT NOT NULL REFERENCES workspaces(id) ON DELETE CASCADE,
    sha TEXT NOT NULL,
    PRIMARY KEY (workspace_id, sha)
);
-- A conflict handoff belongs to the branch, including across replacement workers.
CREATE TABLE IF NOT EXISTS pipeline_conflicts (
    workspace_id TEXT NOT NULL REFERENCES workspaces(id) ON DELETE CASCADE,
    sha TEXT NOT NULL,
    PRIMARY KEY (workspace_id, sha)
);
-- The commits the session review's edit route made (the person's own edits):
-- only the daemon writes them, so they never un-audit a session's work.
CREATE TABLE IF NOT EXISTS review_edits (
    workspace_id TEXT NOT NULL REFERENCES workspaces(id) ON DELETE CASCADE,
    sha TEXT NOT NULL,
    PRIMARY KEY (workspace_id, sha)
);
-- The PR of a session's branch (POST /v1/sessions/{root}/pr: only the person
-- opens one): one per session and branch, so none is ever opened twice.
-- url is NULL while it is being opened; pushed_sha: the commit last pushed to it.
CREATE TABLE IF NOT EXISTS session_prs (
    root_id TEXT NOT NULL,
    branch TEXT NOT NULL,
    url TEXT,
    pushed_sha TEXT,
    auto INTEGER NOT NULL DEFAULT 0,
    opened_at REAL NOT NULL,
    merged_at REAL,                 -- when gh first reported the PR merged (session_review.poll_merged)
    PRIMARY KEY (root_id, branch)
);
-- The forge can change a PR's head after the session pushes. Keep its final
-- head, any locally known fallback, and the landing boundary in the session's history.
CREATE TABLE IF NOT EXISTS session_pr_merge_heads (
    root_id TEXT NOT NULL,
    branch TEXT NOT NULL,
    url TEXT NOT NULL,
    forge_head_sha TEXT NOT NULL,
    local_head_sha TEXT,
    landed_sha TEXT,
    PRIMARY KEY (root_id, branch)
);
-- A durable claim prevents overlapping daemons from merging the same PR twice.
-- Keep failed attempts for the Inbox; only poll_merged records an actual merge.
CREATE TABLE IF NOT EXISTS session_pr_merges (
    url TEXT PRIMARY KEY,
    state TEXT NOT NULL,            -- merging | submitted | failed | pushing (a phase landing's push)
    owner TEXT,                    -- unique token whose session-pr-merge marker is held while acting
    error TEXT
);
-- The failed CI check runs of a session PR's head its supervisor was told about
-- (session_review._notify_pr_ci_failure; check_name and run: pr_state_of's failed_runs).
CREATE TABLE IF NOT EXISTS session_pr_failed_runs (
    url TEXT NOT NULL,
    head_sha TEXT NOT NULL,
    check_name TEXT NOT NULL,
    run TEXT NOT NULL,
    PRIMARY KEY (url, head_sha, check_name, run)
);
-- What a phase landing's push (session_pr_merges state 'pushing') sends to the PR at url: kept with
-- the claim, so a push whose owner went away is reconciled against the PR's head before any merge.
CREATE TABLE IF NOT EXISTS session_pr_pushes (
    url TEXT PRIMARY KEY,
    sha TEXT NOT NULL
);
-- A session PR adopted from one opened with gh on another branch name: where it really lives,
-- so a Push of the session branch is refused instead of missing it.
CREATE TABLE IF NOT EXISTS session_pr_heads (
    root_id TEXT NOT NULL,
    branch TEXT NOT NULL,
    head_ref TEXT NOT NULL,
    PRIMARY KEY (root_id, branch)
);
-- A ready session's PR as brindle prepared it for the person's approval
-- (routes_actions.prepare_pr): the pre-PR checks run on sha, nothing pushed.
-- state: checking | passed | failed (check_cmd and output: the failing check);
-- checks: the JSON list of commands that passed on sha (only those are reused).
CREATE TABLE IF NOT EXISTS session_pr_prep (
    root_id TEXT NOT NULL,
    branch TEXT NOT NULL,
    sha TEXT NOT NULL,
    state TEXT NOT NULL,
    title TEXT,
    checks TEXT,
    check_cmd TEXT,
    output TEXT,
    prepared_at REAL NOT NULL,
    PRIMARY KEY (root_id, branch)
);
-- Notification acknowledgements, separate from the requests they describe.
CREATE TABLE IF NOT EXISTS inbox_dismissed (
    key TEXT PRIMARY KEY
);
-- Observed team objections, including before their Library doc is linked to a local plan.
CREATE TABLE IF NOT EXISTS inbox_team_changes (
    owner TEXT NOT NULL,
    doc_id TEXT NOT NULL,
    thread_id INTEGER NOT NULL,
    PRIMARY KEY (owner, doc_id, thread_id)
);
-- Confirmed change requests this account sent. Outbox receipts can be pruned.
CREATE TABLE IF NOT EXISTS inbox_revision_waits (
    owner TEXT NOT NULL,
    org_id TEXT,
    doc_id TEXT NOT NULL,
    title TEXT NOT NULL,
    author TEXT NOT NULL,
    author_name TEXT,
    rev INTEGER NOT NULL,
    version INTEGER NOT NULL,
    thread_id INTEGER NOT NULL,
    sent_at REAL NOT NULL,
    requested TEXT,
    checked_at REAL NOT NULL,
    PRIMARY KEY (owner, doc_id)
);
-- Recurring requests whose Inbox presentation alone has no occurrence id.
CREATE TABLE IF NOT EXISTS inbox_occurrences (
    source TEXT PRIMARY KEY,
    generation INTEGER NOT NULL
);
-- The pull requests waiting on the person's review on GitHub, as last read (brindle.inbox_github).
CREATE TABLE IF NOT EXISTS inbox_github_reviews (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    state TEXT NOT NULL
);
-- The last conclusive PR check result, even if its Inbox card is dismissed.
CREATE TABLE IF NOT EXISTS inbox_pr_states (
    source TEXT PRIMARY KEY,
    state TEXT NOT NULL,
    generation INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS provider_updates (
    provider TEXT PRIMARY KEY,
    checked_at REAL NOT NULL,
    target TEXT,
    state TEXT NOT NULL DEFAULT 'pending'
);
-- Legacy PR dismissals and the opened marker written by the Open PR action.
CREATE TABLE IF NOT EXISTS session_pr_declined (
    root_id TEXT NOT NULL,
    branch TEXT NOT NULL,
    sha TEXT NOT NULL,
    PRIMARY KEY (root_id, branch)
);
-- A session branch against origin/<default> as brindle last synced it
-- (brindle.session_sync). state: synced | behind (its checkout was dirty) |
-- conflict (files: the JSON list); upstream_sha: the origin commit looked at;
-- told_sha: the origin commit the supervisor was last told about.
CREATE TABLE IF NOT EXISTS session_sync (
    repo_root TEXT NOT NULL,
    branch TEXT NOT NULL,
    upstream_sha TEXT NOT NULL,
    state TEXT NOT NULL,
    files TEXT,
    told_sha TEXT,
    updated_at REAL NOT NULL,
    PRIMARY KEY (repo_root, branch)
);
-- The pending work from successful upstream syncs in a session checkout.
-- A null old_sha leaves only the milestone handoff to finish.
-- The milestone range advances independently when it is handed to autopilot.
-- Released is 0 until use and 1 after release. The claim tracks the live helper independently.
CREATE TABLE IF NOT EXISTS session_sync_checks (
    workspace_id TEXT NOT NULL REFERENCES workspaces(id) ON DELETE CASCADE,
    branch TEXT NOT NULL,
    old_sha TEXT,
    new_sha TEXT NOT NULL,
    milestone_base TEXT,
    released INTEGER NOT NULL DEFAULT 0,
    claim TEXT,
    PRIMARY KEY (workspace_id, branch)
);
-- Keep the attempt count separate from the shipped check table.
CREATE TABLE IF NOT EXISTS session_sync_check_dispatch (
    workspace_id TEXT NOT NULL,
    branch TEXT NOT NULL,
    attempts INTEGER NOT NULL,
    PRIMARY KEY (workspace_id, branch),
    FOREIGN KEY (workspace_id, branch) REFERENCES session_sync_checks(workspace_id, branch) ON DELETE CASCADE
);
-- The Git ref and SQLite cannot commit together. Save the range before a merge
-- moves HEAD so an interrupted sync can still publish its check obligation.
-- A null attempt count means the session has yet to release the intent.
CREATE TABLE IF NOT EXISTS session_sync_check_intents (
    workspace_id TEXT NOT NULL REFERENCES workspaces(id) ON DELETE CASCADE,
    branch TEXT NOT NULL,
    old_sha TEXT NOT NULL,
    upstream_sha TEXT NOT NULL,
    checks INTEGER NOT NULL,
    attempts INTEGER,
    PRIMARY KEY (workspace_id, branch)
);
-- Completed failures awaiting the checkout's current supervisor.
CREATE TABLE IF NOT EXISTS session_sync_check_notices (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    workspace_id TEXT NOT NULL REFERENCES workspaces(id) ON DELETE CASCADE,
    branch TEXT NOT NULL,
    new_sha TEXT NOT NULL,
    body TEXT NOT NULL
);
-- One automatic resolution attempt per conflicting origin commit, retained
-- after failure so repeated syncs do not start another worker.
CREATE TABLE IF NOT EXISTS session_sync_resolvers (
    repo_root TEXT NOT NULL,
    branch TEXT NOT NULL,
    upstream_sha TEXT NOT NULL,
    task_id TEXT,
    PRIMARY KEY (repo_root, branch, upstream_sha)
);
-- Unlanded session work, independent of whether origin has been merged in.
CREATE TABLE IF NOT EXISTS session_drift (
    repo_root TEXT NOT NULL,
    branch TEXT NOT NULL,
    oldest_at REAL,
    file_count INTEGER NOT NULL,
    drifting INTEGER NOT NULL,
    PRIMARY KEY (repo_root, branch)
);
-- The supervisors told that a repo no longer refreshes on its own: origin wants
-- credentials (session_sync.tell_refused_fetches). Goes once origin answers again.
CREATE TABLE IF NOT EXISTS fetch_refused_notices (
    root_id TEXT NOT NULL REFERENCES agents(id) ON DELETE CASCADE,
    repo_root TEXT NOT NULL,
    told_at REAL NOT NULL,
    PRIMARY KEY (root_id, repo_root)
);
-- A session PR that landed on the default branch as a squash (or rebase):
-- squash_sha is that commit, covers_sha the session commit the PR carried,
-- so a later sync records it as merged instead of re-applying it.
CREATE TABLE IF NOT EXISTS session_squashes (
    repo_root TEXT NOT NULL,
    branch TEXT NOT NULL,
    squash_sha TEXT NOT NULL,
    covers_sha TEXT NOT NULL,
    recorded_at REAL NOT NULL,
    PRIMARY KEY (repo_root, squash_sha)
);
-- A session PR that merged but whose landing commit (merge or squash) isn't
-- known yet: looked up at each sync until it is (brindle.session_sync).
CREATE TABLE IF NOT EXISTS session_pr_landings (
    root_id TEXT NOT NULL,
    repo_root TEXT NOT NULL,
    branch TEXT NOT NULL,
    url TEXT NOT NULL,
    covers_sha TEXT NOT NULL,
    attempts INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (repo_root, branch, url)
);
-- The one reviewer of a workspace's commit (agents.request_review): only the
-- dispatcher that inserts or takes over this row starts it. slot is '' for
-- the commit's review, or the profile of a configured second review.
CREATE TABLE IF NOT EXISTS review_claims (
    workspace_id TEXT NOT NULL REFERENCES workspaces(id) ON DELETE CASCADE,
    sha TEXT NOT NULL,
    slot TEXT NOT NULL,
    agent_id TEXT,                  -- NULL while its dispatcher is still starting it
    claimed_at REAL NOT NULL,
    PRIMARY KEY (workspace_id, sha, slot)
);
-- A launch whose CLI hasn't shown its input box yet, and the model calls
-- spent reading its startup prompts (brindle.prompt_answer).
CREATE TABLE IF NOT EXISTS startup_prompts (
    agent_id TEXT PRIMARY KEY REFERENCES agents(id) ON DELETE CASCADE,
    pane TEXT NOT NULL,
    launched_at REAL NOT NULL,
    calls INTEGER NOT NULL DEFAULT 0,
    pending INTEGER NOT NULL DEFAULT 1
);
CREATE TABLE IF NOT EXISTS agent_reported_spend (
    agent_id TEXT PRIMARY KEY,
    reported_usd REAL NOT NULL,
    updated_at REAL NOT NULL
);
-- The shared knowledge layer (brindle.knowledge owns these). kb_events is the
-- append-only source of truth; intents and decisions are projections rebuilt
-- from it.
CREATE TABLE IF NOT EXISTS kb_events (
    id TEXT PRIMARY KEY,
    repo_key TEXT NOT NULL,
    kind TEXT NOT NULL,
    payload TEXT NOT NULL,
    actor TEXT,
    session TEXT,
    machine TEXT,
    ts REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS kb_events_repo ON kb_events(repo_key, ts);
-- The local event bus (brindle.bus owns this): append-only, short-lived.
CREATE TABLE IF NOT EXISTS events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts REAL NOT NULL,
    kind TEXT NOT NULL,
    repo_root TEXT,
    root_id TEXT,
    agent_id TEXT,
    workspace_id TEXT,
    task_id TEXT,
    payload TEXT NOT NULL DEFAULT '{}'
);
CREATE INDEX IF NOT EXISTS events_ts ON events(ts);
-- Per-stage pipeline timings rolled up from events as they are pruned
-- (brindle.bus.rollup_stage_timings): one row per UTC day, repo and stage.
-- ``samples`` (JSON seconds) lets a later prune of the same day merge exactly.
CREATE TABLE IF NOT EXISTS stage_timings (
    day TEXT NOT NULL,
    repo_root TEXT NOT NULL,
    stage TEXT NOT NULL,
    n INTEGER NOT NULL,
    median_s REAL NOT NULL,
    p90_s REAL NOT NULL,
    samples TEXT NOT NULL,
    PRIMARY KEY (day, repo_root, stage)
);
-- Stages begun in events already pruned, waiting for their end event.
CREATE TABLE IF NOT EXISTS stage_open (
    workspace_id TEXT NOT NULL,
    stage TEXT NOT NULL,
    who TEXT NOT NULL,
    ts REAL NOT NULL,
    PRIMARY KEY (workspace_id, stage, who)
);
CREATE TABLE IF NOT EXISTS intents (
    session_root TEXT NOT NULL,
    repo_key TEXT NOT NULL,
    summary TEXT NOT NULL,
    paths TEXT NOT NULL,
    status TEXT NOT NULL,
    updated_at REAL NOT NULL,
    PRIMARY KEY (session_root, repo_key)
);
-- Shared decisions, a projection of decision events: scope is a JSON list of
-- path globs ([] for the whole repo); a superseded row keeps its text.
CREATE TABLE IF NOT EXISTS decisions (
    id TEXT PRIMARY KEY,
    repo_key TEXT NOT NULL,
    topic TEXT NOT NULL,
    body TEXT NOT NULL,
    rationale TEXT NOT NULL,
    scope TEXT NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('proposed', 'accepted', 'superseded')),
    author_session TEXT,
    link TEXT,
    supersedes TEXT,
    created_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS decisions_repo ON decisions(repo_key, status);
CREATE TABLE IF NOT EXISTS context_receipts (
    task_id TEXT NOT NULL,
    item_kind TEXT NOT NULL,
    item_id TEXT NOT NULL,
    content_hash TEXT NOT NULL,
    PRIMARY KEY (task_id, item_kind, item_id)
);
-- A session's drafts of analysis docs (brindle.pro.analysis_docs owns these):
-- kept apart from the agent and workspace rows, which may go first.
CREATE TABLE IF NOT EXISTS analysis_drafts (
    session TEXT NOT NULL,
    branch TEXT NOT NULL,
    doc_id TEXT NOT NULL,
    workspace_id TEXT,
    drafter TEXT NOT NULL,
    state TEXT NOT NULL CHECK (state IN ('open', 'clash', 'publish', 'drop')),
    PRIMARY KEY (session, branch, doc_id)
);
CREATE INDEX IF NOT EXISTS analysis_drafts_ws ON analysis_drafts(workspace_id, branch, state);
-- Knowledge sources and their indexed documents (brindle.kb owns these; the
-- kb_fts full-text table is made in DB._migrate, as SQLite may lack FTS5).
CREATE TABLE IF NOT EXISTS kb_sources (
    id TEXT PRIMARY KEY,
    repo_key TEXT NOT NULL,
    kind TEXT NOT NULL,
    scope TEXT NOT NULL,
    mode TEXT NOT NULL DEFAULT 'indexed' CHECK (mode IN ('indexed', 'federated')),
    visibility TEXT NOT NULL DEFAULT 'repo' CHECK (visibility IN ('repo', 'personal', 'org')),
    credential_name TEXT,
    retention_days INTEGER,
    sync_cursor TEXT,
    added_at REAL NOT NULL,
    UNIQUE (repo_key, kind, scope)
);
CREATE TABLE IF NOT EXISTS kb_docs (
    id INTEGER PRIMARY KEY,
    source_id TEXT NOT NULL REFERENCES kb_sources(id) ON DELETE CASCADE,
    external_id TEXT NOT NULL,
    url TEXT,
    title TEXT,
    updated_at REAL,
    content_hash TEXT NOT NULL,
    tombstoned INTEGER NOT NULL DEFAULT 0,
    UNIQUE (source_id, external_id)
);
CREATE TABLE IF NOT EXISTS kb_chunks (
    id TEXT PRIMARY KEY,
    doc_id INTEGER NOT NULL REFERENCES kb_docs(id) ON DELETE CASCADE,
    heading_path TEXT NOT NULL,
    text TEXT NOT NULL,
    quarantined TEXT
);
-- Imported folders added to the personal library (brindle.pro.analysis_imports):
-- the folder, and a cache of each file sent (path to hash, plus the doc it became).
-- Every row names the identity that authorized it (backend, user, org, scope); a different
-- signed-in identity sees the folder as local and leaves these rows alone.
CREATE TABLE IF NOT EXISTS kb_import_library (
    source_id TEXT NOT NULL REFERENCES kb_sources(id) ON DELETE CASCADE,
    identity TEXT NOT NULL,
    added_at REAL NOT NULL,
    pending INTEGER NOT NULL DEFAULT 0,   -- files the last upload could not send
    -- adding | in_library | removing (no row: local); removing is kept until the server
    -- confirms every delete.
    state TEXT NOT NULL DEFAULT 'in_library' CHECK (state IN ('adding', 'in_library', 'removing')),
    -- The one operation working on the folder (brindle.pro.analysis_imports): claimed in a
    -- transaction, recorded against only while op_token still matches, until op_until.
    op TEXT CHECK (op IN ('add', 'sync', 'remove')),
    op_token TEXT,
    op_until REAL,
    PRIMARY KEY (source_id, identity)
);
-- Folder removals the server has not confirmed for a source that was deleted meanwhile. Not
-- tied to the source, so they outlive it until the folder DELETE succeeds.
CREATE TABLE IF NOT EXISTS kb_import_removals (
    source_id TEXT NOT NULL,
    identity TEXT NOT NULL,
    PRIMARY KEY (source_id, identity)
);
CREATE TABLE IF NOT EXISTS kb_import_uploads (
    source_id TEXT NOT NULL REFERENCES kb_sources(id) ON DELETE CASCADE,
    identity TEXT NOT NULL,
    external_id TEXT NOT NULL,
    content_hash TEXT NOT NULL,
    doc_id TEXT NOT NULL,
    PRIMARY KEY (source_id, identity, external_id)
);
-- Only an explicit session request creates a document inbox item.
CREATE TABLE IF NOT EXISTS doc_requests (
    id TEXT PRIMARY KEY,
    agent_id TEXT NOT NULL REFERENCES agents(id) ON DELETE CASCADE,
    doc_id BLOB NOT NULL,          -- integer local id or opaque server string id, without coercion
    title TEXT,
    section TEXT,
    why TEXT NOT NULL,
    created_at REAL NOT NULL
);
-- PRs whose brindle footer brindle has already checked or added once
-- (workspaces.ensure_pr_footer): never touched again, so a later edit stands.
CREATE TABLE IF NOT EXISTS pr_footer_done (
    url TEXT PRIMARY KEY
);
-- A supervisor's operational memory (brindle.supervisor_state owns this): a
-- compact JSON state folded from the event bus up to ``last_event``, which a
-- restart seeds the fresh session with.
CREATE TABLE IF NOT EXISTS supervisor_state (
    root_id TEXT PRIMARY KEY REFERENCES agents(id) ON DELETE CASCADE,
    state TEXT NOT NULL,
    last_event INTEGER NOT NULL DEFAULT 0,
    restarts INTEGER NOT NULL DEFAULT 0,
    updated_at REAL NOT NULL
);
-- What the sweep reaped (brindle.reap): tmux sessions, stopped supervisors,
-- superseded workers, notices sent once. `brindle doctor` lists recent rows;
-- an 'idle_supervisor' row is an Inbox item while its root stays paused.
CREATE TABLE IF NOT EXISTS reaped (
    at REAL NOT NULL,
    kind TEXT NOT NULL,
    target TEXT NOT NULL,          -- a tmux session name or an agent id
    root_id TEXT,                  -- the session root it belonged to, if known
    detail TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS reaped_target ON reaped(kind, target);
CREATE INDEX IF NOT EXISTS kb_chunks_doc ON kb_chunks(doc_id);
CREATE TABLE IF NOT EXISTS kb_links (
    chunk_id TEXT NOT NULL REFERENCES kb_chunks(id) ON DELETE CASCADE,
    symbol TEXT NOT NULL,
    node_id TEXT NOT NULL,
    PRIMARY KEY (chunk_id, node_id)
);
CREATE TABLE IF NOT EXISTS kb_embeddings (
    chunk_id TEXT PRIMARY KEY REFERENCES kb_chunks(id) ON DELETE CASCADE,
    model TEXT NOT NULL,
    vector BLOB NOT NULL
);
-- Offers and one-use requests from the person (brindle.visual_offers).
CREATE TABLE IF NOT EXISTS visual_offers (
    id TEXT PRIMARY KEY,
    root_id TEXT NOT NULL REFERENCES agents(id) ON DELETE CASCADE,
    question_hash TEXT NOT NULL,
    question TEXT NOT NULL,
    kind TEXT NOT NULL,
    counts TEXT NOT NULL,
    state TEXT NOT NULL,
    created_at REAL NOT NULL,
    changed_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS visual_grants (
    root_id TEXT PRIMARY KEY REFERENCES agents(id) ON DELETE CASCADE,
    remaining INTEGER NOT NULL,
    explicit INTEGER NOT NULL,
    scope TEXT NOT NULL DEFAULT 'visual'
);
CREATE TABLE IF NOT EXISTS visual_scoped_grants (
    root_id TEXT NOT NULL REFERENCES agents(id) ON DELETE CASCADE,
    remaining INTEGER NOT NULL,
    explicit INTEGER NOT NULL,
    scope TEXT NOT NULL DEFAULT 'visual',
    PRIMARY KEY (root_id, scope)
);
CREATE TABLE IF NOT EXISTS visual_input_state (
    root_id TEXT PRIMARY KEY REFERENCES agents(id) ON DELETE CASCADE,
    generation INTEGER NOT NULL,
    sequence INTEGER NOT NULL,
    observer INTEGER NOT NULL,
    invalidated_at REAL NOT NULL DEFAULT 0
);
-- The order person messages were taken in, per session: a message whose model call
-- (brindle.intent) is still out holds its turn, and a newer message's takes it over.
CREATE TABLE IF NOT EXISTS visual_person_turns (
    root_id TEXT PRIMARY KEY REFERENCES agents(id) ON DELETE CASCADE,
    turn INTEGER NOT NULL
);
-- v0.6.24 still expects this table when sharing the database.
CREATE TABLE IF NOT EXISTS person_model_grants (
    root_id TEXT NOT NULL REFERENCES agents(id) ON DELETE CASCADE,
    profile TEXT NOT NULL,
    words TEXT NOT NULL,
    said_at REAL NOT NULL,
    PRIMARY KEY (root_id, profile)
);
""" + _REPO_MODEL_GRANTS_SCHEMA + """
CREATE TABLE IF NOT EXISTS agent_milestone_profiles (
    root_id TEXT NOT NULL REFERENCES agents(id) ON DELETE CASCADE,
    title TEXT NOT NULL,
    profile TEXT NOT NULL,
    PRIMARY KEY (root_id, title, profile)
);
-- Each ask of the person's for a plan (a message, or Yes to the offer), by when they made it.
-- One proposal or draft uses it (used); a cancel in chat does too. Kept, so a repeated report
-- of the same message asks nothing again.
CREATE TABLE IF NOT EXISTS visual_plan_asks (
    root_id TEXT NOT NULL REFERENCES agents(id) ON DELETE CASCADE,
    asked_at REAL NOT NULL,
    used INTEGER NOT NULL DEFAULT 0,
    offer INTEGER NOT NULL DEFAULT 0,   -- 1: a Yes to the offer to plan the goal
    PRIMARY KEY (root_id, asked_at)
);
-- What the person typed lately, for publish_visual's `asked` to be checked
-- against. A row is spent by the one publication it allows; the rest go after
-- visual_offers.FOLD. source: 'grant' when this same message raised the
-- session's grant, which spending the row also spends. staged:
-- reported by the app, waiting for the CLI's hook to report that same prompt.
CREATE TABLE IF NOT EXISTS visual_person_words (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    root_id TEXT NOT NULL REFERENCES agents(id) ON DELETE CASCADE,
    words TEXT NOT NULL,
    source TEXT,
    staged INTEGER NOT NULL DEFAULT 0,
    created_at REAL NOT NULL
);
-- Visuals an agent published into a session (brindle.visuals owns these):
-- the current revision's question and options, the person's answer to it.
-- Deleted with their session; a kept copy is a kept_visuals row instead.
CREATE TABLE IF NOT EXISTS visuals (
    id TEXT PRIMARY KEY,
    root_id TEXT NOT NULL,         -- the session (its root agent)
    repo_root TEXT NOT NULL,       -- the session's repo: pages are under its .brindle/visuals/
    by_agent TEXT NOT NULL,        -- who published the current revision
    kind TEXT NOT NULL,            -- visual | plan (analysis_doc: an older finished-doc page)
    title TEXT NOT NULL,
    rev INTEGER NOT NULL,
    question TEXT,
    options TEXT,                  -- JSON [{id, label, detail}] of the current revision
    answer TEXT,                   -- JSON {option, note, at, rev}
    read_rev INTEGER NOT NULL DEFAULT 0,
    dismissed_rev INTEGER NOT NULL DEFAULT 0,  -- the revision the person dismissed without answering
    answered_in_chat_rev INTEGER NOT NULL DEFAULT 0,
    consented_by TEXT,             -- the session supervisor that published it with the person's consent
    kept_at REAL,
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS visuals_root ON visuals(root_id, created_at);
CREATE TABLE IF NOT EXISTS pending_visual_removals (
    visual_id TEXT PRIMARY KEY REFERENCES visuals(id) ON DELETE CASCADE
);
CREATE TABLE IF NOT EXISTS inbox_visual_questions (
    visual_id TEXT PRIMARY KEY REFERENCES visuals(id) ON DELETE CASCADE,
    rev INTEGER NOT NULL,
    occurrence TEXT NOT NULL,
    asked_by TEXT
);
CREATE TABLE IF NOT EXISTS kept_visuals (
    id TEXT PRIMARY KEY,           -- the visual's id; outlives the visual and its session
    title TEXT NOT NULL,
    from_session TEXT NOT NULL,
    from_session_name TEXT NOT NULL,
    repo TEXT NOT NULL,            -- its page is under this repo's .brindle/kept/visuals/
    rev INTEGER NOT NULL,
    answer TEXT,
    kept_at REAL NOT NULL,
    refused_checksum TEXT
);
""" + _KEPT_VISUAL_VERSIONS_SCHEMA + """
CREATE TABLE IF NOT EXISTS kept_visual_stages (
    visual_id TEXT PRIMARY KEY REFERENCES kept_visuals(id) ON DELETE CASCADE,
    checksum TEXT NOT NULL
);
-- Planning docs (brindle.plans): a plan is a visuals row of kind 'plan' with
-- this row beside it. While one is open or redirected, the session's queued
-- tasks wait; the person's approval releases them. Written plans survive workspace removal.
CREATE TABLE IF NOT EXISTS plans (
    id TEXT PRIMARY KEY,           -- the plan's visual id
    root_id TEXT NOT NULL,         -- the session (its root agent)
    rev INTEGER NOT NULL,
    markdown TEXT NOT NULL,        -- the current revision, as the supervisor wrote it
    decisions TEXT NOT NULL,       -- JSON [{id, title, options, mine, challenge}]
    split TEXT NOT NULL,           -- JSON [{id, title, after, files, test}]
    state TEXT NOT NULL,           -- open | redirected | approved
    decision TEXT,                 -- JSON {approved, picks, comments, note, at, rev}: the person's
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL,
    ask TEXT,                      -- the person's request restated by the supervisor, if given
    approval_notice TEXT,          -- author inbox notice retained after a cancelled share is removed
    library_doc_id TEXT,           -- the plan's one Library document, private or shared
    owner TEXT                     -- Brindle account, empty if signed out, NULL for unknown legacy owners
);
CREATE INDEX IF NOT EXISTS plans_root ON plans(root_id, state);
CREATE TABLE IF NOT EXISTS plan_archives (
    plan_id TEXT PRIMARY KEY REFERENCES plans(id) ON DELETE CASCADE,
    archived_at REAL NOT NULL
);
-- A plan-first answer can precede the plan itself. Keep the association
-- with the original inbox row so recovery never guesses from message text.
CREATE TABLE IF NOT EXISTS plan_messages (
    message_id INTEGER PRIMARY KEY REFERENCES inbox(id) ON DELETE CASCADE,
    plan_id TEXT REFERENCES plans(id) ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS plan_messages_plan ON plan_messages(plan_id, message_id);
CREATE TABLE IF NOT EXISTS plan_card_completions (
    plan_id TEXT NOT NULL REFERENCES plans(id) ON DELETE CASCADE,
    version INTEGER NOT NULL,
    worker_id TEXT NOT NULL,
    summary TEXT NOT NULL,
    completed_at REAL NOT NULL,
    landed TEXT,
    PRIMARY KEY (plan_id, version, worker_id)
);
CREATE TABLE IF NOT EXISTS plan_reply_holds (
    plan_id TEXT PRIMARY KEY REFERENCES plans(id) ON DELETE CASCADE,
    lease TEXT NOT NULL
);
-- A plan as a design doc (brindle.plan_docs): every revision, the supervisor's
-- and the person's own edits alike; the plans row holds the current one.
CREATE TABLE IF NOT EXISTS plan_history_events (
    plan_id TEXT NOT NULL REFERENCES plans(id) ON DELETE CASCADE,
    event_key TEXT NOT NULL,
    kind TEXT NOT NULL,
    actor TEXT NOT NULL,
    rev INTEGER,
    version INTEGER,
    at REAL NOT NULL,
    observed INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (plan_id, event_key)
);
CREATE TABLE IF NOT EXISTS plan_revisions (
    plan_id TEXT NOT NULL REFERENCES plans(id) ON DELETE CASCADE,
    rev INTEGER NOT NULL,
    author TEXT NOT NULL,          -- supervisor | person | teammate:<sub> (from the Library)
    source TEXT NOT NULL,          -- proposal | edit | suggestion | restore | as_built
    title TEXT,
    lede TEXT NOT NULL,
    sections TEXT NOT NULL,        -- JSON [{id, title, kind, markdown, caption}]
    markdown TEXT NOT NULL,
    decisions TEXT NOT NULL,
    split TEXT NOT NULL,
    ask TEXT,
    changed TEXT NOT NULL,         -- JSON: the section ids this revision changed
    created_at REAL NOT NULL,
    discarded_at REAL,             -- a discarded draft's revision: kept as history, never a version
    PRIMARY KEY (plan_id, rev)
);
-- A plan's frozen versions (docs/design/plan-versions.md): "Ask for approval"
-- freezes the draft revision as Version N. Approval is per version.
CREATE TABLE IF NOT EXISTS plan_versions (
    plan_id TEXT NOT NULL REFERENCES plans(id) ON DELETE CASCADE,
    version INTEGER NOT NULL,      -- 1, 2, ...: the person's numbering
    rev INTEGER NOT NULL,          -- the plan_revisions row frozen as this version
    state TEXT NOT NULL,           -- asking | approved | building | paused | shipped | archived
    asked_by TEXT NOT NULL,        -- person | teammate:<sub>
    asked_at REAL NOT NULL,
    approved_at REAL,
    built_at REAL,
    paused_at REAL,                -- set while a draft pauses it; NULL once it resumes
    archived_at REAL,
    library_rev INTEGER,           -- the Library's frozen revision (POST /design/freeze); NULL unshared
    as_built_commit TEXT,          -- set: the plan as built (brindle.plan_as_built), checked against this commit
    as_built_by TEXT,              -- the session (root agent id) that wrote its text
    PRIMARY KEY (plan_id, version)
);
-- A builder's request to revise the version it is building (brindle.plan_revision_requests): only the
-- person answers it, and the plan is unchanged until they accept.
CREATE TABLE IF NOT EXISTS plan_revision_requests (
    id TEXT PRIMARY KEY,
    plan_id TEXT NOT NULL REFERENCES plans(id) ON DELETE CASCADE,
    root_id TEXT NOT NULL,         -- the session that asked; an open request ends if the plan moves to another
    version INTEGER NOT NULL,      -- the plan_versions row building when it asked
    rev INTEGER NOT NULL,          -- plans.rev then: an open request ends once the plan moves past either
    reason TEXT NOT NULL,          -- the builder's words, shown to the person
    state TEXT NOT NULL,           -- open | accepting | accepted | declined | expired
    draft_rev INTEGER,             -- the draft accepting it opened; NULL while accepting: not known to be open yet
    note TEXT,                     -- the person's feedback, kept with their answer before the Library is asked
    unsure INTEGER NOT NULL DEFAULT 0,  -- attempts that may have opened the Library's draft: none shown not to
    created_at REAL NOT NULL,
    changed_at REAL NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS plan_revision_requests_open ON plan_revision_requests(plan_id)
    WHERE state IN ('open', 'accepting');
-- "Compare with the code" (brindle.plan_as_built): one version's comparison, and whose turn it is.
CREATE TABLE IF NOT EXISTS plan_comparisons (
    plan_id TEXT NOT NULL REFERENCES plans(id) ON DELETE CASCADE,
    version INTEGER NOT NULL,      -- the plan_versions row compared
    state TEXT NOT NULL,           -- comparing | review | updating | proposed | done | closed
    turn INTEGER NOT NULL,         -- +1 on every move, so a press from an older screen is refused
    asked_at REAL NOT NULL,        -- the person's last Compare
    reported_at REAL,              -- the session's last report; NULL: none yet
    commit_sha TEXT,               -- the commit the last report checked the version against
    as_built_rev INTEGER,          -- the held as-built text (plan_revisions, source as_built)
    as_built_by TEXT,              -- the session (root agent id) that wrote it
    library_rev INTEGER,           -- the live draft's revision when a freeze of that text was asked
    note TEXT,                     -- what the person asked to have written differently in that text
    PRIMARY KEY (plan_id, version)
);
-- One difference: the session writes what it found, only the person writes choice and note.
CREATE TABLE IF NOT EXISTS plan_differences (
    plan_id TEXT NOT NULL,
    version INTEGER NOT NULL,
    id TEXT NOT NULL,              -- the session's stable id: reporting it again updates this row
    section TEXT,                  -- the plan section's id; NULL: the plan has nothing about it
    kind TEXT NOT NULL,            -- missing | different | extra
    plan_says TEXT NOT NULL,
    code_does TEXT NOT NULL,
    refs TEXT NOT NULL,            -- JSON: ["src/a.py:12", ...]
    state TEXT NOT NULL,           -- open | to_fix | accepted | fixed
    choice TEXT,                   -- fix | accept: the person's last choice
    note TEXT,
    reported_at REAL NOT NULL,
    chosen_at REAL,
    PRIMARY KEY (plan_id, version, id),
    FOREIGN KEY (plan_id, version) REFERENCES plan_comparisons(plan_id, version) ON DELETE CASCADE
);
-- Keep deleted request numbers reserved so an old reader cannot act on a replacement request.
CREATE TABLE IF NOT EXISTS plan_version_watermarks (
    plan_id TEXT PRIMARY KEY REFERENCES plans(id) ON DELETE CASCADE,
    version INTEGER NOT NULL
);
-- A plan's private save to its one Library document (plans.library_doc_id; shared_docs.save_private):
-- which revision the document holds. A plan whose latest version (its draft before the first) isn't
-- local_rev owes a save, which the background pass (shared_docs.sync_open) makes. With the person's
-- library on this Mac nothing is owed: the local library keeps the plan (plans._to_library).
CREATE TABLE IF NOT EXISTS plan_library_saves (
    plan_id TEXT PRIMARY KEY REFERENCES plans(id) ON DELETE CASCADE,
    owner TEXT NOT NULL,           -- the account whose Library holds the document
    local_rev INTEGER,             -- the plan revision the document holds; NULL: none yet
    local_version INTEGER,         -- approval number saved with local_rev; NULL for a draft
    accepted_version INTEGER,      -- number confirmed by the Library, unknown on older servers
    remote_rev INTEGER,            -- the Library revision holding it; NULL: unknown (read the head)
    claimed_at REAL,               -- a save under way; one older than CLAIM_FOR is presumed dead
    refused_at REAL                -- the Library refused the last save: the pass waits before the next
);
-- Approval numbers an answered write from this machine gave a plan's Library document: the only proof a
-- number is this copy's to withdraw (shared_docs._withdrawn_ask).
CREATE TABLE IF NOT EXISTS plan_library_sent (
    plan_id TEXT NOT NULL REFERENCES plans(id) ON DELETE CASCADE,
    doc_id TEXT NOT NULL,
    version INTEGER NOT NULL,
    PRIMARY KEY (plan_id, doc_id, version)
);
-- The progress this machine published for a plan it builds (brindle.plan_progress): for the build
-- claim ``claim`` (the server's build.at), the body the Library last accepted and the last one tried.
-- A publish that didn't land is owed and sent again at the next event; a stale-claim refusal stops
-- publishing for that claim. A newer claim starts the row afresh.
CREATE TABLE IF NOT EXISTS plan_progress (
    plan_id TEXT PRIMARY KEY REFERENCES plans(id) ON DELETE CASCADE,
    claim INTEGER NOT NULL,        -- build.at, whole seconds, as the server sent it
    sent TEXT,                     -- JSON body the Library accepted last; NULL: none yet
    tried TEXT,                    -- JSON body of the last attempt
    owed TEXT,                     -- NULL, 'failed' (sent again at the next pass) or 'refused' (422: sent
                                   -- again once the board changes)
    error TEXT,                    -- why the last attempt didn't land
    stopped INTEGER NOT NULL DEFAULT 0,   -- the Library refused this claim (403 forbidden): nothing more is sent
    at REAL NOT NULL
);
-- Comment threads on a plan, anchored to a text range, a diagram, a decision
-- or a whole section; a suggestion is a thread with a replacement; replies
-- name their thread in parent_id.
CREATE TABLE IF NOT EXISTS plan_threads (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    plan_id TEXT NOT NULL REFERENCES plans(id) ON DELETE CASCADE,
    parent_id INTEGER REFERENCES plan_threads(id) ON DELETE CASCADE,
    rev INTEGER NOT NULL,          -- the revision it was written on
    kind TEXT NOT NULL,            -- comment | suggestion | reply
    anchor TEXT,                   -- JSON, see brindle.plan_docs
    author TEXT NOT NULL,          -- person | supervisor | teammate:<sub> (from the Library)
    body TEXT NOT NULL,
    after TEXT,                    -- a suggestion's replacement for the anchored text
    attachments TEXT NOT NULL,     -- JSON [{name, ref}]
    status TEXT NOT NULL,          -- open | resolved | accepted | rejected
    resolved_by TEXT,
    resolved_by_name TEXT,
    resolved_at REAL,
    sent_rev INTEGER,              -- the verdict that carried it to the supervisor
    failed_question_id INTEGER,    -- the question whose delivery this system reply reports
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS plan_threads_plan ON plan_threads(plan_id, parent_id);
CREATE TABLE IF NOT EXISTS plan_teammate_names (
    plan_id TEXT NOT NULL REFERENCES plans(id) ON DELETE CASCADE,
    sub TEXT NOT NULL,
    name TEXT NOT NULL,
    PRIMARY KEY (plan_id, sub)
);
-- Exact Brindle account ownership, recorded at supervisor launch. Unknown is
-- deliberately absent, never a wildcard when routing a shared-doc question.
CREATE TABLE IF NOT EXISTS supervisor_accounts (
    agent_id TEXT PRIMARY KEY REFERENCES agents(id) ON DELETE CASCADE,
    owner TEXT NOT NULL
);
-- The account a removed session was recorded under, so links to what it published still open.
CREATE TABLE IF NOT EXISTS removed_session_accounts (
    agent_id TEXT PRIMARY KEY,
    owner TEXT NOT NULL
);
CREATE TRIGGER IF NOT EXISTS keep_removed_session_account AFTER DELETE ON supervisor_accounts BEGIN
    INSERT OR REPLACE INTO removed_session_accounts (agent_id, owner) VALUES (OLD.agent_id, OLD.owner);
END;
CREATE TABLE IF NOT EXISTS doc_questions (
    doc_id TEXT NOT NULL,
    thread_id INTEGER NOT NULL,
    owner TEXT NOT NULL,
    agent_id TEXT REFERENCES agents(id) ON DELETE SET NULL,
    state TEXT NOT NULL,
    answer TEXT,
    reply_after INTEGER,
    message_id INTEGER,
    waiting_prompt TEXT,
    PRIMARY KEY (doc_id, thread_id, owner)
);
CREATE TABLE IF NOT EXISTS doc_visual_replies (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    doc_id TEXT NOT NULL,
    owner TEXT NOT NULL,
    org_id TEXT,
    thread_id INTEGER,
    question TEXT NOT NULL,
    attempted_answer TEXT NOT NULL
);
-- Votes on a plan's decisions (Confirm A): one per voter and decision.
CREATE TABLE IF NOT EXISTS plan_outbox (
    seq INTEGER PRIMARY KEY,
    owner TEXT NOT NULL,
    doc TEXT NOT NULL,
    client_id TEXT NOT NULL,
    tail TEXT NOT NULL,
    payload TEXT NOT NULL,
    prior_match INTEGER,
    attempted INTEGER NOT NULL DEFAULT 0,
    keyed INTEGER,
    repo TEXT,
    state TEXT NOT NULL DEFAULT 'waiting',
    code TEXT,
    sent_at REAL,
    UNIQUE(owner, doc, client_id)
);
CREATE TABLE IF NOT EXISTS plan_votes (
    plan_id TEXT NOT NULL REFERENCES plans(id) ON DELETE CASCADE,
    decision_id TEXT NOT NULL,
    voter TEXT NOT NULL,
    option_id TEXT NOT NULL,
    rev INTEGER NOT NULL,
    at REAL NOT NULL,
    PRIMARY KEY (plan_id, decision_id, voter)
);
-- Own answers on a plan's decisions (brindle.plan_docs.add_answer): an option
-- row someone typed, layered on the revision's immutable options. author is
-- 'person' or 'teammate:<account>'. For a shared plan, sent_text is the text
-- the Library last acknowledged for the person's answer on revision sent_rev
-- (NULL: never sent), and removed keeps a sent answer the person took back
-- until the Library has dropped it too.
CREATE TABLE IF NOT EXISTS plan_answers (
    plan_id TEXT NOT NULL REFERENCES plans(id) ON DELETE CASCADE,
    answer_id TEXT NOT NULL,
    decision_id TEXT NOT NULL,
    author TEXT NOT NULL,
    text TEXT NOT NULL,
    at REAL NOT NULL,
    sent_text TEXT,
    sent_rev INTEGER,
    removed INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (plan_id, answer_id)
);
-- The doc format a plan was written with (brindle.doc_templates): its
-- template, kept as it was so a later change never rewrites the doc, and
-- its reference (DES-0042). No row: the plan was written without a format.
CREATE TABLE IF NOT EXISTS plan_formats (
    plan_id TEXT PRIMARY KEY REFERENCES plans(id) ON DELETE CASCADE,
    template TEXT,                 -- JSON {id, name, default, sections}; NULL with a reference only
    reference TEXT,
    team TEXT,                     -- the team it was shared with, whose format its gates follow
    created_at REAL NOT NULL
);
-- The next number of each reference pattern (DES-{number}) on this machine.
CREATE TABLE IF NOT EXISTS doc_references (
    pattern TEXT PRIMARY KEY,
    next INTEGER NOT NULL
);
-- A plan shared through the Library (brindle.pro.shared_docs): its document,
-- which local revision the Library's head holds, and the last review state.
CREATE TABLE IF NOT EXISTS plan_shares (
    plan_id TEXT PRIMARY KEY REFERENCES plans(id) ON DELETE CASCADE,
    doc_id TEXT,                   -- NULL while the document is being created
    owner TEXT NOT NULL,           -- the account that shared it
    remote_rev INTEGER NOT NULL DEFAULT 0,
    local_rev INTEGER NOT NULL DEFAULT 0,
    review TEXT NOT NULL DEFAULT '{}',   -- JSON: reviewers, sign-offs, who is pending, ready
    claimed_at REAL,               -- set while a create or a push is under way
    org_id TEXT,                   -- the org it was shared from; NULL on a share older than this column
    lapsed_at REAL,                -- when the server last confirmed that account and org have no Team plan;
                                   -- NULL once a check fails. Honoured while recent (shared_docs.lapse_stands)
    unconfirmed TEXT,              -- why the Library couldn't confirm the review (plans.UNCONFIRMED); NULL once it answers
    approve_wanted TEXT,           -- JSON: the person's Approve, held until the Library answers (plans.settle_held_approval)
    approve_refused TEXT,          -- why a held Approve wasn't applied, for the person
    access_refused TEXT,           -- the Library refused this account access; NULL once it next gives a whole answer
    review_asked INTEGER NOT NULL DEFAULT 0,  -- 1 once any review state seen here had required reviewers or org rules
    names_pending TEXT,             -- set when an unavailable directory left names to resolve
    -- The Library refused a revision's text for good (a 4xx that is no stale head, org rule or sign-in):
    -- its HTTP status, its error code if it gave one, the local revision refused and the body's size in
    -- bytes. The background pass posts it again only from text_next_attempt. A new revision (plan_docs.
    -- insert_revision), an explicit sync or the Library taking the text clears them (shared_docs).
    text_refused INTEGER,
    text_refused_code TEXT,
    text_refused_rev INTEGER,
    text_refused_size INTEGER,
    text_next_attempt REAL,
    -- JSON [{sub, required}]: reviewers the person named while the plan was a draft, which is
    -- quiet (plans.is_quiet). Asked when they ask for approval; until then the gate waits on them.
    reviewers_wanted TEXT,
    -- JSON {"wanted": reviewers_wanted as it was} when a draft started on a version: discarding
    -- the draft puts it back, so nobody named only on that draft is asked (plans.discard_draft).
    reviewers_at_draft TEXT
);
-- Which Library revision holds each local revision of a plan: as a private save recorded it
-- (shared_docs._settle_save), and as the share's (local_rev, remote_rev) link had it whenever
-- publish, import or restore set it. The two numberings differ (a plan shared at its local r2 is
-- the Library's r1). Scoped to the Library document, whose revisions never change, so it outlasts
-- a share of it, and a link to another document drops it. The triggers keep it whatever writes
-- the link, the pair a change leaves behind included; the newest link wins for a local revision,
-- except over the revision numbered as this copy's version. Shares from before the table get
-- their current pair.
CREATE TABLE IF NOT EXISTS plan_share_revs (
    plan_id TEXT NOT NULL REFERENCES plans(id) ON DELETE CASCADE,
    doc_id TEXT NOT NULL,
    local_rev INTEGER NOT NULL,
    remote_rev INTEGER NOT NULL,
    version INTEGER,               -- the approval number the Library confirmed for it, the same as here; else NULL
    PRIMARY KEY (plan_id, doc_id, local_rev)
);
""" + ";\n".join(_PLAN_SHARE_REVS_TRIGGERS) + """;
INSERT OR IGNORE INTO plan_share_revs (plan_id, doc_id, local_rev, remote_rev)
SELECT plan_id, doc_id, local_rev, remote_rev FROM plan_shares
 WHERE doc_id IS NOT NULL AND remote_rev > 0 AND local_rev > 0;
-- A change to one person's share still on its way to the Library
-- (brindle.pro.share_invites): written before the Library hears of it, so
-- the share panel answers at once and the daemon lands it in the background,
-- after a restart too. One row per change: a person's newest row is what
-- the panel shows, and their newest acknowledged row is what is sent.
CREATE TABLE IF NOT EXISTS plan_invites (
    id INTEGER PRIMARY KEY AUTOINCREMENT,   -- never reused: an answer to an older send never matches a newer change
    plan_id TEXT NOT NULL REFERENCES plans(id) ON DELETE CASCADE,
    sub TEXT NOT NULL,
    receipt TEXT NOT NULL UNIQUE,        -- the app sends it back once it has the answer that named it
    acked INTEGER NOT NULL DEFAULT 0,    -- 1 once it did, or the person sent it from the panel: only then is it sent
    op TEXT NOT NULL DEFAULT 'invite',   -- invite | remove
    access TEXT NOT NULL,                -- view | comment | edit
    sign_off INTEGER NOT NULL DEFAULT 0,
    owner TEXT NOT NULL,                 -- the account that asked: sent only as that account
    org_id TEXT,
    tries INTEGER NOT NULL DEFAULT 0,    -- since the person asked: the backoff and its limit
    sent INTEGER NOT NULL DEFAULT 0,     -- 1 while the Library may hold a grant for this person from here:
                                         -- set by any attempt to share, kept by later changes, cleared by a removal
    due_at REAL NOT NULL,
    error TEXT,                          -- why the last attempt didn't land; it is still being tried
    failed TEXT,                         -- the Library refused it: shown with Try again, not sent until then
    created_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS plan_invites_person ON plan_invites(plan_id, sub, id);
-- The repo a Library folder was made for (brindle.pro.library_folders): the
-- server keeps folders per person, team or org and refuses any other field,
-- so which repo a folder belongs to is kept here, by the folder it names.
CREATE TABLE IF NOT EXISTS library_folder_repos (
    scope_kind TEXT NOT NULL,      -- user | group | org
    scope_id TEXT NOT NULL,
    folder_id TEXT NOT NULL,
    repo TEXT NOT NULL,            -- the repo's root, as the app names it
    PRIMARY KEY (scope_kind, scope_id, folder_id)
);
-- This machine's replica of a shared doc's live draft (brindle.plan_drafts):
-- its Loro state and the peer id it writes under, in one row, so the id is
-- never used without the changes already written under it. seq goes up on
-- every write, so a holder that missed one reloads before writing.
CREATE TABLE IF NOT EXISTS plan_drafts (
    doc_id TEXT PRIMARY KEY,       -- the Library document
    peer_id INTEGER NOT NULL UNIQUE,
    state BLOB NOT NULL,           -- a Loro snapshot
    seq INTEGER NOT NULL,
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL,
    supervisor_peer INTEGER        -- the peer id the session's supervisor writes under; NULL until it first does
);
-- The draft text handed to the supervisor (plans.read_draft), by the id its
-- next write names: its changes are worked out against this, never against
-- the draft as it is when they land. Gone with the replica.
CREATE TABLE IF NOT EXISTS plan_draft_bases (
    id TEXT PRIMARY KEY,
    plan_id TEXT NOT NULL REFERENCES plans(id) ON DELETE CASCADE,
    doc_id TEXT NOT NULL REFERENCES plan_drafts(doc_id) ON DELETE CASCADE,
    texts TEXT NOT NULL,           -- JSON: section id (or lede) -> the text handed over
    created_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS plan_draft_bases_plan ON plan_draft_bases(plan_id, created_at);
-- Updates a replica received before the changes they build on: a snapshot
-- leaves them out, so they wait here and are imported again on every load.
CREATE TABLE IF NOT EXISTS plan_draft_pending (
    n INTEGER PRIMARY KEY AUTOINCREMENT,
    doc_id TEXT NOT NULL REFERENCES plan_drafts(doc_id) ON DELETE CASCADE,
    data BLOB NOT NULL
);
CREATE INDEX IF NOT EXISTS plan_draft_pending_doc ON plan_draft_pending(doc_id, n);
-- A replica's last generations before plan_drafts.rebuild replaced it: their
-- state and held-back updates, so an app window still on one has its late
-- changes translated onto the current replica, never merged into it as is.
CREATE TABLE IF NOT EXISTS plan_draft_retired (
    doc_id TEXT NOT NULL,
    made REAL NOT NULL,            -- the generation (plan_drafts.created_at) it was
    state BLOB NOT NULL,           -- a Loro snapshot
    pending TEXT NOT NULL,         -- JSON list of base64 updates still waiting on others
    PRIMARY KEY (doc_id, made)
);
-- A replica's link to the server's live relay (brindle.pro.live_docs). The
-- outbox is every change the replica holds past relay_version, so unsent
-- edits outlive a restart with the replica itself. seed: the texts a replica
-- made here before its first join was seeded with, the base its local edits
-- are re-typed from onto the relay's own seed.
CREATE TABLE IF NOT EXISTS live_docs (
    doc_id TEXT PRIMARY KEY,
    relay_version BLOB,            -- a Loro version vector; NULL until the first join
    seed TEXT,                     -- JSON {section: text}, until the first join
    seed_version BLOB,             -- the replica's version once seeded (who changed what since), likewise
    sent_version BLOB,             -- the replica's version as last sent: the relay may hold it, acknowledged or not
    updated_at REAL NOT NULL
);
-- Replica numbers the relay issued to this account for a doc: the replica's
-- own, and those lent to the app's windows. Claimed again on every join.
CREATE TABLE IF NOT EXISTS live_doc_peers (
    doc_id TEXT NOT NULL,
    peer INTEGER NOT NULL,
    role TEXT NOT NULL,            -- 'replica' | 'window'
    PRIMARY KEY (doc_id, peer)
);
-- Edits typed offline that the relay refused as stale (the author-offline
-- lock lapsed): each kept here, with the text it was made against, until it
-- stands on the plan as a suggestion or comment (brindle.pro.live_docs).
CREATE TABLE IF NOT EXISTS live_doc_offline (
    n INTEGER PRIMARY KEY AUTOINCREMENT,
    doc_id TEXT NOT NULL,
    section TEXT NOT NULL,
    base TEXT NOT NULL,            -- the section's live text the edit was made against
    start INTEGER NOT NULL,        -- where in base
    before TEXT NOT NULL,          -- what it replaced there ('' for an insertion)
    after TEXT NOT NULL,           -- what it wrote ('' for a deletion)
    key TEXT NOT NULL UNIQUE       -- its identity: the plan_threads.origin of what it is filed as
);
-- Documents whose owner chose Stop sharing while the Library was out of reach:
-- their teams and org lose access at the next pass that reaches it.
CREATE TABLE IF NOT EXISTS plan_unshares (
    doc_id TEXT PRIMARY KEY,
    owner TEXT NOT NULL,
    created_at REAL NOT NULL
);
-- A task a cancelled plan held: it waits for the supervisor's start_now or cancel_task, not
-- for the plan (brindle.plans.cancel, brindle.tasks.plan_holds).
CREATE TABLE IF NOT EXISTS plan_cancel_holds (
    task_id TEXT PRIMARY KEY,
    plan_id TEXT NOT NULL,
    created_at REAL NOT NULL
);
-- A task the supervisor assigned outside its open plan (assign's outside_plan): it runs at once,
-- and the plan's reader lists it, with its reason, under "Running alongside this plan".
CREATE TABLE IF NOT EXISTS plan_alongside (
    plan_id TEXT NOT NULL REFERENCES plans(id) ON DELETE CASCADE,
    task_id TEXT NOT NULL REFERENCES tasks(id) ON DELETE CASCADE,
    reason TEXT NOT NULL,
    created_at REAL NOT NULL,
    PRIMARY KEY (plan_id, task_id)
);
-- Which local thread or reply each Library thread or reply became, so a pull
-- adds it once; status is the Library's as last seen. A negative remote_id is
-- a thread with no Library thread: status 'sending' for one sent whose answer
-- hasn't come back, otherwise one written before sharing, which stays here.
CREATE TABLE IF NOT EXISTS plan_share_threads (
    plan_id TEXT NOT NULL REFERENCES plans(id) ON DELETE CASCADE,
    remote_id INTEGER NOT NULL,
    local_id INTEGER NOT NULL REFERENCES plan_threads(id) ON DELETE CASCADE,
    status TEXT NOT NULL,
    delivered_at REAL,
    PRIMARY KEY (plan_id, remote_id)
);
"""

_JOBS_SCHEMA = """
-- Daemon-owned and adopted jobs (brindle.jobs). Avoid persisting raw argv
-- where it may contain credentials; store command_key and redacted command_display.
CREATE TABLE IF NOT EXISTS jobs (
    id TEXT PRIMARY KEY,
    owner_agent_id TEXT NOT NULL REFERENCES agents(id) ON DELETE CASCADE,
    workspace_id TEXT NOT NULL REFERENCES workspaces(id) ON DELETE CASCADE,
    repo_root TEXT NOT NULL DEFAULT '',
    source TEXT NOT NULL DEFAULT 'owned',
    request_key TEXT NOT NULL,
    request_digest TEXT NOT NULL DEFAULT '',
    command_key TEXT NOT NULL,
    command_display TEXT NOT NULL,
    parser_kind TEXT NOT NULL DEFAULT 'generic',
    cwd TEXT NOT NULL,
    policy_digest TEXT NOT NULL DEFAULT '',
    receipt_state TEXT NOT NULL DEFAULT 'reserved',
    reservation_expires_at REAL,
    receipt_acked_at REAL,
    wrapper_id TEXT,
    wrapper_state_path TEXT,
    pid INTEGER,
    pgid INTEGER,
    process_created_at REAL,
    boot_id TEXT,
    log_path TEXT,
    log_inode INTEGER,
    log_cursor INTEGER NOT NULL DEFAULT 0,
    log_truncated INTEGER NOT NULL DEFAULT 0,
    parser_state TEXT,
    max_progress_gap_seconds REAL,
    created_at REAL NOT NULL,
    started_at REAL,
    last_progress_at REAL,
    last_output_at REAL,
    checked_at REAL,
    expected_duration_seconds REAL NOT NULL DEFAULT 1200.0,
    progress_window_seconds REAL NOT NULL DEFAULT 90.0,
    estimate_source TEXT NOT NULL DEFAULT 'default',
    due_at REAL,
    lifecycle TEXT NOT NULL DEFAULT 'reserved',
    health TEXT NOT NULL DEFAULT 'starting',
    health_reasons TEXT NOT NULL DEFAULT '[]',
    incident_generation INTEGER NOT NULL DEFAULT 0,
    stale_recovered INTEGER NOT NULL DEFAULT 0,
    finished_at REAL,
    exit_code INTEGER,
    term_signal INTEGER,
    failure_reason TEXT,
    kill_requested_at REAL,
    kill_requested_by TEXT,
    kill_claim_id TEXT,
    wrapper_birth TEXT,
    UNIQUE (owner_agent_id, request_key)
);
CREATE INDEX IF NOT EXISTS idx_jobs_live_due ON jobs (lifecycle, due_at);
CREATE INDEX IF NOT EXISTS idx_jobs_owner ON jobs (owner_agent_id, created_at);
CREATE INDEX IF NOT EXISTS idx_jobs_workspace ON jobs (workspace_id, created_at);
-- Health incidents and owner -> supervisor -> person escalation state for jobs.
CREATE TABLE IF NOT EXISTS job_incidents (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    job_id TEXT NOT NULL REFERENCES jobs(id) ON DELETE CASCADE,
    generation INTEGER NOT NULL,
    reasons TEXT NOT NULL,
    rung TEXT NOT NULL,
    recipient_id TEXT,
    rung_state TEXT NOT NULL DEFAULT 'pending',
    unavailable_reasons TEXT NOT NULL DEFAULT '{}',
    opened_at REAL NOT NULL,
    due_at REAL NOT NULL,
    owner_delivered_at REAL,
    supervisor_delivered_at REAL,
    person_delivered_at REAL,
    delivered_at REAL,
    acknowledged_at REAL,
    resolved_at REAL,
    resolution_reason TEXT,
    delivery_keys TEXT NOT NULL DEFAULT '{}',
    owner_delivery_key TEXT,
    supervisor_delivery_key TEXT,
    person_delivery_key TEXT,
    UNIQUE (job_id, generation)
);
CREATE INDEX IF NOT EXISTS idx_job_incidents_open_due ON job_incidents (resolved_at, due_at);
CREATE INDEX IF NOT EXISTS idx_job_incidents_job ON job_incidents (job_id, generation);
"""

_AGENT_WAITS_SCHEMA = """
CREATE TABLE IF NOT EXISTS agent_waits (
    agent_id TEXT PRIMARY KEY REFERENCES agents(id) ON DELETE CASCADE,
    kind TEXT NOT NULL CHECK (kind IN ('background', 'declared', 'job')),
    description TEXT NOT NULL,
    command TEXT,
    task_ids TEXT,                   -- JSON list of task ids
    task_types TEXT,                 -- JSON list of task types
    output_path TEXT,
    pid INTEGER,
    until_ts REAL,
    path TEXT,
    since REAL NOT NULL,
    last_cpu REAL,
    last_size INTEGER,
    last_mtime REAL,
    last_progress_at REAL NOT NULL,
    last_output_at REAL NOT NULL,
    exited_at REAL,
    checked_at REAL,
    alerted_at REAL,
    job_id TEXT REFERENCES jobs(id)
);
"""

_AGENT_WAITS_TRIGGER_STATEMENTS = (
    """CREATE TRIGGER IF NOT EXISTS agents_clear_waits_before_delete BEFORE DELETE ON agents
BEGIN
    DELETE FROM agent_waits WHERE agent_id = OLD.id;
END""",
    """CREATE TRIGGER IF NOT EXISTS workspaces_clear_waits_before_delete BEFORE DELETE ON workspaces
BEGIN
    DELETE FROM agent_waits WHERE agent_id IN (SELECT id FROM agents WHERE workspace_id = OLD.id);
END""",
)

# Policy decisions counted by day (see brindle.permission_asks).
DECISION_COUNTS_SCHEMA = """CREATE TABLE IF NOT EXISTS permission_decision_counts (
    day INTEGER NOT NULL,           -- UTC days since the Unix epoch
    repo_root TEXT NOT NULL,
    kind TEXT NOT NULL,
    cause TEXT NOT NULL,
    outcome TEXT NOT NULL,
    chunk INTEGER NOT NULL,         -- 0, 1, ...: the bucket's timestamps, a bounded number per row
    count INTEGER NOT NULL,
    timestamps BLOB NOT NULL,       -- packed doubles for exact partial-day windows
    PRIMARY KEY (day, repo_root, kind, cause, outcome, chunk)
) WITHOUT ROWID"""

SCHEMA += DECISION_COUNTS_SCHEMA + ";\n" + _JOBS_SCHEMA + _AGENT_WAITS_SCHEMA + """
-- Per-agent waiting and reminder metrics (outlives session pruning like history).
CREATE TABLE IF NOT EXISTS agent_wait_metrics (
    agent_id TEXT PRIMARY KEY,
    repo_root TEXT,
    profile TEXT,
    reminders_bg_empty INTEGER NOT NULL DEFAULT 0,
    reminders_bg_nonempty INTEGER NOT NULL DEFAULT 0,
    wait_spells INTEGER NOT NULL DEFAULT 0,
    wait_seconds REAL NOT NULL DEFAULT 0.0,
    ceiling_hits INTEGER NOT NULL DEFAULT 0,
    stall_alerts INTEGER NOT NULL DEFAULT 0,
    created_at REAL NOT NULL DEFAULT 0.0,
    updated_at REAL NOT NULL DEFAULT 0.0
);
CREATE TABLE IF NOT EXISTS agent_wait_events (
    agent_id TEXT NOT NULL REFERENCES agent_wait_metrics(agent_id) ON DELETE CASCADE,
    recorded_at REAL NOT NULL,
    metric TEXT NOT NULL,
    duration REAL NOT NULL DEFAULT 0,
    stall_activity REAL
);
CREATE INDEX IF NOT EXISTS agent_wait_events_at ON agent_wait_events(recorded_at);
CREATE UNIQUE INDEX IF NOT EXISTS agent_wait_events_stall
    ON agent_wait_events(agent_id, stall_activity) WHERE stall_activity IS NOT NULL;
-- Wall-clock duration and progress-gap history of finished background commands
-- and owned jobs, keyed by (repo_root, norm_command). Owned jobs write a
-- versioned key prefix ('job:v1:<digest>') into norm_command and populate
-- max_progress_gap_seconds; legacy background-wait rows leave it NULL.
CREATE TABLE IF NOT EXISTS background_command_runs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    repo_root TEXT NOT NULL,
    norm_command TEXT NOT NULL,
    raw_command TEXT NOT NULL,
    duration_seconds REAL NOT NULL,
    finished_at REAL NOT NULL,
    max_progress_gap_seconds REAL
);
CREATE INDEX IF NOT EXISTS idx_bg_cmd_runs_lookup ON background_command_runs (repo_root, norm_command);
-- Where a plan's code was when its supervisor was removed. tip: the commit its branch was at, as
-- the branch may be deleted and its name taken by another session.
CREATE TABLE IF NOT EXISTS retained_plan_refs (
    plan_id TEXT PRIMARY KEY REFERENCES plans(id) ON DELETE CASCADE,
    branch TEXT NOT NULL,
    base_branch TEXT,
    tip TEXT
);
-- What a plan worker left that outlives its workspace (plan_ownership: a build given up records
-- it): its branch, once its worker launched, and the commit its merge landed on the session branch
-- at (a squash merge's own commit), so a worker cleaned up after merging still counts done; and
-- handed_on, the id of its task a release stopped to hand the build on (unfinished, not cancelled).
-- pushed: the commit this machine put on the part's shared branch (plan_parts) and the Library took,
-- until that branch is deleted: only a branch still at it is ever deleted.
CREATE TABLE IF NOT EXISTS plan_task_work (
    plan_id TEXT NOT NULL REFERENCES plans(id) ON DELETE CASCADE,
    worker_id TEXT NOT NULL,
    branch TEXT,
    landed TEXT,
    handed_on TEXT,
    pushed TEXT,
    PRIMARY KEY (plan_id, worker_id)
);
-- team chat: f3
-- The device cache of Team chat (docs/design/team-chat/spec.md, 5.4): brindle.chat_cache alone
-- writes these. A conversation's type and an event's kind are free text with no check, so a new
-- type needs no schema change (5.14). have: every event at or below it is applied; head: the
-- highest heard of. The outbox's kind column is _migrate_team_chat_f3's. rereads_reactions only marks
-- that _migrate_reaction_rereads ran.
CREATE TABLE IF NOT EXISTS chat_convs (
    org TEXT NOT NULL,
    conv TEXT NOT NULL,
    type TEXT NOT NULL DEFAULT '',
    row TEXT NOT NULL DEFAULT '{}',
    have INTEGER NOT NULL DEFAULT 0,
    head INTEGER NOT NULL DEFAULT 0,
    floor INTEGER NOT NULL DEFAULT 0,
    read_seq INTEGER NOT NULL DEFAULT 0,
    mentions INTEGER NOT NULL DEFAULT 0,
    muted INTEGER NOT NULL DEFAULT 0,
    follow TEXT NOT NULL DEFAULT '[]',
    ended_at INTEGER,
    read_revision INTEGER NOT NULL DEFAULT 0,
    rereads_reactions INTEGER NOT NULL DEFAULT 1,
    PRIMARY KEY (org, conv)
);
-- thread (c1): 0 for a row of the conversation's own log, else the root's seq for a reply in that
-- thread, whose seq is then its thread_seq (the server keeps replies in a log of their own and puts
-- only a `thread` pointer event in the conversation's). _migrate_team_chat_c1 rebuilds f3's table.
CREATE TABLE IF NOT EXISTS chat_messages (
    org TEXT NOT NULL,
    conv TEXT NOT NULL,
    thread INTEGER NOT NULL DEFAULT 0,
    seq INTEGER NOT NULL,
    root INTEGER,
    thread_seq INTEGER,
    id TEXT NOT NULL DEFAULT '',
    by_kind TEXT NOT NULL DEFAULT '',
    by_sub TEXT NOT NULL DEFAULT '',
    at INTEGER NOT NULL DEFAULT 0,
    kind TEXT NOT NULL DEFAULT '',
    message TEXT NOT NULL DEFAULT '',
    deleted INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (org, conv, thread, seq)
);
CREATE INDEX IF NOT EXISTS chat_messages_at ON chat_messages (org, at);
CREATE TABLE IF NOT EXISTS chat_person (
    org TEXT NOT NULL,
    name TEXT NOT NULL,
    value TEXT NOT NULL DEFAULT '',
    PRIMARY KEY (org, name)
);
-- An applied `edit` event names its message and carries no text: the message is read again. The row is
-- written in the transaction that moves `have` and deleted once the read succeeded, so a read that
-- failed (or a restart before it) is still owed after `have` has moved past the event. root: 0 for a
-- message of the conversation's own log, else the thread's root.
CREATE TABLE IF NOT EXISTS chat_rereads (
    org TEXT NOT NULL,
    conv TEXT NOT NULL,
    root INTEGER NOT NULL DEFAULT 0,
    target INTEGER NOT NULL,
    PRIMARY KEY (org, conv, root, target)
);
-- Top-level session mentions and thread pointers are recorded with the advance of `have`, so a restart
-- or failed thread read cannot lose mail. done lists sessions already given the message. Settled rows
-- prevent duplicate delivery by a worker still in flight and expire with the cached event.
CREATE TABLE IF NOT EXISTS chat_owed_mail (
    org TEXT NOT NULL,
    conv TEXT NOT NULL,
    seq INTEGER NOT NULL,
    done TEXT NOT NULL DEFAULT '[]',
    settled INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (org, conv, seq)
);
CREATE TABLE IF NOT EXISTS chat_file_cleanup (
    org TEXT NOT NULL,
    path TEXT NOT NULL,
    folder INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (org, path)
);
CREATE TABLE IF NOT EXISTS chat_files (
    org TEXT NOT NULL,
    conv TEXT NOT NULL,
    file TEXT NOT NULL,
    thread INTEGER,
    seq INTEGER NOT NULL DEFAULT 0,
    name TEXT NOT NULL DEFAULT '',
    type TEXT NOT NULL DEFAULT '',
    size INTEGER NOT NULL DEFAULT 0,
    sha256 TEXT NOT NULL DEFAULT '',
    path TEXT NOT NULL DEFAULT '',
    at INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (org, file)
);
CREATE INDEX IF NOT EXISTS chat_files_path ON chat_files(path COLLATE NOCASE);
-- The invalidation and the obligation to remove its bytes survive a restart together.
CREATE TRIGGER IF NOT EXISTS chat_files_cleanup AFTER DELETE ON chat_files WHEN OLD.path!='' BEGIN
    INSERT OR IGNORE INTO chat_file_cleanup(org, path) VALUES (OLD.org, OLD.path);
END;
-- team chat: s2
-- One row per local session ever offered to Team chat (spec.md 5.4, 5.11), keyed by its root agent;
-- brindle.pro.session_log alone writes it. private: the person's switch (or a session started while
-- chat was off). conv: the channel its repository is linked to; session_conv: the server's log
-- conversation. uploaded_seq: last acknowledged server head; log_seq: the transcript seq read so
-- far. sent: the last status sent ({"state", "milestone", "finished"}); status_at: when it was sent.
-- pending: the permission requests published and not yet settled ([{"id", "agent"}]).
CREATE TABLE IF NOT EXISTS chat_sessions (
    root_id TEXT PRIMARY KEY,
    org TEXT NOT NULL DEFAULT '',
    tag TEXT NOT NULL DEFAULT '',
    private INTEGER NOT NULL DEFAULT 0,
    conv TEXT NOT NULL DEFAULT '',
    request TEXT,
    session_conv TEXT,
    uploaded_seq INTEGER NOT NULL DEFAULT 0,
    log_seq INTEGER NOT NULL DEFAULT 0,
    sent TEXT NOT NULL DEFAULT '{}',
    status_at REAL,
    pending TEXT NOT NULL DEFAULT '[]'
);
-- The remote sequence survives sign-out. Never use it as a local transcript position.
CREATE TABLE IF NOT EXISTS chat_log_heads (
    root_id TEXT NOT NULL,
    org TEXT NOT NULL,
    owner TEXT NOT NULL,
    device TEXT NOT NULL,
    head INTEGER NOT NULL,
    PRIMARY KEY (root_id, org, owner, device)
);
-- The first append can reach the server without an answer. Keep its identity across sign-out.
CREATE TABLE IF NOT EXISTS chat_log_attempts (
    root_id TEXT NOT NULL,
    org TEXT NOT NULL,
    owner TEXT NOT NULL,
    device TEXT NOT NULL,
    PRIMARY KEY (root_id, org, owner, device)
);
-- A release or assign of a plan's build under way (plan_ownership._give_up), one per plan: the
-- process running it (pid, and its birth as procs.birth_of reads it), the machine's boot it ran
-- in (boot, as spawn.boot_id reads it; NULL in a record written before it was kept), the
-- request's token, and the step it reached (stopping: nothing sent yet; sending: the request may
-- reach the server, since at). Deleted when the request is answered; one left behind by a
-- process that died is finished by plan_ownership.recover_releases.
CREATE TABLE IF NOT EXISTS plan_releases (
    plan_id TEXT PRIMARY KEY REFERENCES plans(id) ON DELETE CASCADE,
    token TEXT NOT NULL,
    action TEXT NOT NULL,
    pid INTEGER NOT NULL,
    birth TEXT,
    step TEXT NOT NULL,
    at REAL NOT NULL,
    boot TEXT
);
-- Aggregate check tuning metrics, bounded to one row per check kind.
CREATE TABLE IF NOT EXISTS check_share_counters (
    kind TEXT PRIMARY KEY CHECK (kind IN ('merge_gate', 'milestone', 'review', 'warm')),
    runs INTEGER NOT NULL,
    timeout_reruns INTEGER NOT NULL,
    queue_wait_seconds REAL NOT NULL,
    idle_budget_wait_seconds REAL NOT NULL
) WITHOUT ROWID;
-- The moving average of the memory a check command's last run in a repo held, and
-- the workers it had: what its next run is sized by (see check_share.memory_size).
-- ``peak_bytes`` holds that average; the name stays for tables already made.
CREATE TABLE IF NOT EXISTS check_memory (
    repo_root TEXT NOT NULL,
    command TEXT NOT NULL,
    peak_bytes INTEGER NOT NULL,
    width INTEGER NOT NULL,
    updated_at REAL NOT NULL,
    PRIMARY KEY (repo_root, command)
);
-- What each test took when a check last ran it, and what starting a run's
-- xdist workers last cost, per repo (see check_share.workers_for).
CREATE TABLE IF NOT EXISTS test_durations (
    repo_root TEXT NOT NULL,
    file TEXT NOT NULL,
    test TEXT NOT NULL,
    seconds REAL NOT NULL,
    PRIMARY KEY (repo_root, test)
) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS worker_startup (
    repo_root TEXT PRIMARY KEY,
    seconds REAL NOT NULL
) WITHOUT ROWID;
"""


@dataclass
class Workspace:
    id: str
    repo_root: str
    name: str
    kind: str
    branch: str
    base_branch: str | None
    path: str
    port_base: int | None
    tmux_session: str
    created_at: float
    session_root: str | None = None


@dataclass
class Agent:
    id: str
    workspace_id: str
    profile: str
    provider: str
    parent_id: str | None
    mode: str
    status: str
    tmux_window: str
    result: str | None
    created_at: float
    status_since: float | None = None
    task: str | None = None
    session_ref: str | None = None
    stop_blocked: int | None = None
    headless: int | None = None
    transcript_path: str | None = None
    done_when: str | None = None
    dismissed_at: float | None = None
    inbox_socket: str | None = None
    inbox_token: str | None = None
    pipeline: str | None = None
    pipeline_rounds: int | None = None
    stuck_noted: float | None = None
    review_sha: str | None = None
    unreported_noted: float | None = None
    plan_first: int | None = None      # must get its plan approved before editing (brindle.agents.submit_plan)
    plan_state: str | None = None      # proposed | approved | revise
    plan_text: str | None = None       # the plan awaiting a decision (agents.submit_plan), shown in the inbox
    tmux_server: str | None = None     # the private tmux server its window is on (see tmux.current_server)
    stop_reminded_at: float | None = None
    reopened_at: float | None = None
    hooks_off: str | None = None       # why its CLI runs none of brindle's hooks (agents.screen_status)
    reviewing_since: float | None = None   # when its last report put its branch in review (pipeline.on_report)
    review_restarted: float | None = None  # the wait in review whose review was started again (pipeline.restart_review)
    merge_failed: str | None = None        # why the pipeline couldn't merge its approved branch (pipeline.review_state)
    config_home: str | None = None         # its CLI's config home, decided once at spawn (provider_homes); '' the person's own
    weight: str | None = None              # the weight its task was routed as, known from launch (agents.spawn)
    review_slot: str | None = None         # the review claim slot it was started in (gates.standing_reviews)
    failed_why: str | None = None          # why it is 'failed': auth | model | delivery; None from an older brindle
    name: str | None = None                # a session root's name from the person; None: listed by its goal
    agent: str | None = None               # role layer composed onto profile; None keeps legacy loading

@dataclass
class Autopilot:
    root_id: str
    enabled: int
    goal: str | None
    detail: str | None
    state: str
    note: str | None
    progress: int
    nudges: int
    nudged_at: int | None
    created_at: float
    checking_since: float | None = None
    usage_resets_at: float | None = None
    usage_paused_ids: str | None = None
    goals_file: str | None = None      # the goals.md this session's goal was loaded from (status is written back)
    goal_sha: str | None = None        # HEAD when the goal was set (the completion audit's diff base)
    auditor_id: str | None = None      # the reviewer auditing the finished goal
    audit_sha: str | None = None       # the commit the last completion audit judged
    audit_ok: int | None = None        # its verdict
    audit_history: str | None = None   # persistent audit notes and accepted decisions
    question: str | None = None        # the open need_user question the user hasn't answered
    nudged_time: float | None = None   # when the last nudge was sent; never cleared, the backoff ignores it once progress moves past nudged_at
    proposal: str | None = None        # JSON {checks, rules, at}: checks awaiting the user's answer
    external_wait: str | None = None   # JSON {pid, until, path, note}: an outside job
    offer_goal_at: float | None = None  # when the current goal began (workers since count toward its offer)
    plan_offer: str | None = None  # the offer to plan first, see brindle.plans.OFFER_* (None: never made)
    summary: str | None = None        # a short goal label for the sidebar


WAIT_KINDS = ("background", "declared", "job")
DECLARED_WAIT_MARK = "declared-wait"
# agent_marks kind: when the session's goal was first reached ("0": before brindle kept it). Checks run again,
# an audit, a rewording, a small fix and a handover all keep it; a new goal or milestone (autopilot.set_goal)
# clears it.
GOAL_REACHED_MARK = "goal-reached"
RELAUNCH_WAIT_NOTICE = "relaunch-wait-notice"
PERSON_SENDER = "person"
PERSON_LABEL = "the person running brindle"
PERSON_LEAD = f"brindle delivered this message from {PERSON_LABEL}:"
ENDED_WAIT_MARK = "ended-background-wait"   # a background wait its agent's next step ended (end_background_wait)
OWNED_JOB_KEY_VERSION = "v1"
OWNED_JOB_KEY_PREFIX = f"job:{OWNED_JOB_KEY_VERSION}:"


@dataclass
class AgentWait:
    agent_id: str
    kind: str                          # "background" | "declared" | "job"
    description: str
    since: float
    command: str | None = None
    task_ids: list[str] = field(default_factory=list)
    task_types: list[str] = field(default_factory=list)
    output_path: str | None = None
    pid: int | None = None
    until: float | None = None
    path: str | None = None
    last_cpu: float | None = None
    last_size: int | None = None
    last_mtime: float | None = None
    last_progress_at: float = 0.0
    last_output_at: float = 0.0
    exited_at: float | None = None
    checked_at: float | None = None
    alerted_at: float | None = None
    job_id: str | None = None


@dataclass
class AgentWaitMetrics:
    agent_id: str
    repo_root: str | None = None
    profile: str | None = None
    reminders_bg_empty: int = 0
    reminders_bg_nonempty: int = 0
    wait_spells: int = 0
    wait_seconds: float = 0.0
    ceiling_hits: int = 0
    stall_alerts: int = 0
    created_at: float = 0.0
    updated_at: float = 0.0


@dataclass
class BackgroundCommandRun:
    id: int
    repo_root: str
    norm_command: str
    raw_command: str
    duration_seconds: float
    finished_at: float
    max_progress_gap_seconds: float | None = None


_SKIP_VALUE_FLAGS = {"-k", "--filter", "-n", "-m", "--maxfail", "-c", "--rootdir", "--basetemp"}
_PATH_EXTS = (".py", ".ts", ".tsx", ".js", ".jsx", ".rs", ".go", ".sh", ".json", ".toml", ".yaml", ".yml", ".md", ".txt", ".sql")


def normalize_background_command(command: str | None) -> str:
    """Normalize a legacy background command (e.g. ``uv run pytest tests/test_x.py -q``
    -> ``pytest -q``) by stripping env assignments, runner prefixes, file/path
    arguments and variable filter flags so past wall-time runs can be compared."""
    raw = (command or "").strip()
    if not raw:
        return ""
    try:
        tokens = shlex.split(raw)
    except ValueError:
        tokens = raw.split()
    while tokens and re.match(r"^[A-Za-z_][A-Za-z0-9_]*=", tokens[0]):
        tokens.pop(0)
    if len(tokens) >= 2 and os.path.basename(tokens[0]) in ("uv", "poetry", "pipenv") and tokens[1] == "run":
        tokens = tokens[2:]
    if len(tokens) >= 2 and os.path.basename(tokens[0]).startswith("python") and tokens[1] == "-m":
        tokens = tokens[2:]
    elif len(tokens) >= 2 and os.path.basename(tokens[0]) == "npx":
        tokens = tokens[1:]
    if not tokens:
        return ""
    kept = [os.path.basename(tokens[0])]
    skip_next = False
    for tok in tokens[1:]:
        if skip_next:
            skip_next = False
            continue
        if tok in _SKIP_VALUE_FLAGS:
            skip_next = True
            continue
        if any(tok.startswith(f + "=") for f in _SKIP_VALUE_FLAGS):
            continue
        base_tok = tok.split("::", 1)[0]
        if ("/" in tok or "::" in tok or base_tok.endswith(_PATH_EXTS)
                or base_tok.startswith((".", "tests", "test_", "src"))):
            continue
        if tok.startswith("--") and "=" in tok:
            _, _, val = tok.partition("=")
            if "/" in val or val.endswith(_PATH_EXTS) or val.isdigit():
                continue
        if tok.isdigit():
            continue
        kept.append(tok)
    return " ".join(kept)


@dataclass
class LoginState:
    root_id: str
    state: str
    checked_at: float | None = None
    agent_id: str | None = None
    refresh_cmd: str | None = None
    expired_at: float | None = None
    noticed: str | None = None
    next_check: float | None = None
    delay: float | None = None
    interrupted: str | None = None
    account: str | None = None


SMALL_FIX = "small_fix"   # Milestone.kind of a fast-path fix's row


@dataclass
class Milestone:
    id: int
    root_id: str
    position: int
    title: str
    check_cmd: str | None
    detail: str | None
    status: str
    checked_at: float | None
    output: str | None
    checked_sha: str | None = None
    passed_sha: str | None = None
    profile: str | None = None
    repo: str | None = None
    state: str | None = None
    state_why: str | None = None
    ever_passed: int | None = None   # 1 once any check passed, whatever sha it ran at
    phase_name: str | None = None    # the goal's phase this milestone sits in (goals.md `phase:`)
    kind: str | None = None          # SMALL_FIX: a fast-path fix's row, never checked, done when its branch merges


class GoalArchiveError(RuntimeError):
    """A session's goal couldn't be archived in a form a reopened branch can
    take back: whatever was about to delete its rows must keep them."""


@dataclass
class GoalArchive:
    """A deleted session's goal, kept for its branch (see the goal_archives table)."""
    root_id: str
    repo_root: str | None
    branch: str | None
    tip: str | None
    archived_at: float
    goal: str                       # JSON: the autopilot fields and the milestones
    goals_text: str | None = None
    restored_by: str | None = None
    restored_at: float | None = None
    branch_mark: str | None = None  # the branch's lifecycle token (autopilot._branch_mark)


# The milestone fields a goal archive keeps (results included).
_ARCHIVED_MILESTONE = ("title", "check_cmd", "detail", "status", "checked_at", "output", "checked_sha",
                       "passed_sha", "profile", "repo", "state", "state_why", "ever_passed", "phase_name", "kind")


_EXIT = re.compile(r"\(exit (-?\d+)\)\s*$")


def check_state(passed: bool, output: str, had_passed: bool) -> tuple[str, str | None]:
    """A milestone check's state and, for ``failed`` (the check couldn't be
    done), why. A non-zero exit is ``not_done``, or ``regressed`` if the
    milestone had passed before; only exit 126/127 or a timeout couldn't run."""
    if passed:
        return "passed", None
    if "isn't attached to this session" in (output or ""):
        return "failed", "repo isn't attached"
    if m := _EXIT.search(output or ""):
        code = int(m.group(1))
        if code in (126, 127):
            return "failed", "command not found" if code == 127 else "command not runnable"
        # Negative: killed by that signal; 128+n: how a shell reports the same.
        if code < 0 or (code > 128 and code - 128 in signal.valid_signals()):
            return "failed", f"crashed: killed by signal {-code if code < 0 else code - 128}"
    if t := re.search(r"\(timed out after (\d+)s\)\s*$", output or ""):
        return "failed", f"timed out after {t.group(1)}s"
    return ("regressed" if had_passed else "not_done"), None


@dataclass
class SessionRepo:
    root_id: str
    alias: str
    repo_root: str
    added_at: float
    branch: str | None = None


@dataclass
class Review:
    id: int
    workspace_id: str
    sha: str
    reviewer_id: str | None
    approved: int
    summary: str | None
    created_at: float
    review_slot: str | None = None
    reviewer_created_at: float | None = None


@dataclass
class HistoryEntry:
    id: int
    repo_root: str
    ts: float
    kind: str
    agent_id: str | None
    branch: str | None
    profile: str | None
    task: str | None
    result: str | None
    tokens: str | None


@dataclass
class LearnedRule:
    repo_root: str
    key: str
    profile: str
    title: str
    rule: str
    checks: str | None
    findings: str
    branches: str
    status: str
    created_at: float
    decided_at: float | None = None


@dataclass
class RoutingDecision:
    id: int
    repo_root: str
    ts: float
    task_id: str | None
    agent_id: str | None
    weight: str | None
    baseline_profile: str
    profile: str
    learned: int
    prior: int = 0
    review_rounds: int = 0
    escalations: int = 0
    outcome: str | None = None
    demoted_from: str | None = None
    budget_state: str | None = None
    seeded_at: float | None = None
    agent: str | None = None


@dataclass
class CheckResult:
    workspace_id: str
    sha: str
    command: str
    ok: int
    output: str | None
    created_at: float


@dataclass
class NativeSubagent:
    id: str
    parent_id: str
    agent_type: str | None
    started_at: float
    ended_at: float | None


@dataclass
class PoolEntry:
    path: str
    repo_root: str
    base_branch: str
    base_sha: str
    branch: str
    fingerprint: str
    port_base: int | None
    ready: int
    created_at: float
    claim_token: str | None = None


@dataclass
class PoolClaim:
    path: str
    claim_token: str
    repo_root: str
    base_branch: str
    base_sha: str
    branch: str
    fingerprint: str
    port_base: int | None
    state: str
    claimed_at: float
    target_branch: str | None = None


@dataclass
class Message:
    id: int
    agent_id: str
    sender_id: str | None
    body: str
    created_at: float
    delivered_at: float | None
    held: int | None = None
    noticed_at: float | None = None


@dataclass
class OpenItem:
    worker_id: str
    supervisor_id: str
    kind: str
    detail: str
    opened_at: float
    stop_at: float
    level: int = 0
    retiring_at: float | None = None


@dataclass
class Task:
    id: str
    repo_root: str
    agent_id: str | None
    caller_id: str | None
    caller_ws_id: str
    profile: str
    task_text: str
    mode: str
    isolate: int
    branch: str | None
    done_when: str | None
    files: str | None
    depends_on: str | None
    state: str
    created_at: float
    started_at: float | None = None
    plan_first: int | None = None
    weight: str | None = None
    analysis_doc: int | None = None    # retired (sessions no longer ask for analysis docs); kept for old rows
    waiting: str | None = None         # pending only for room on the machine: why (brindle.tasks.wait_for_room)
    waiting_since: float | None = None
    pipeline: str | None = None        # the pipeline state its worker starts in (brindle.pipeline)
    forced: int | None = None          # 1: a supervisor started it despite the load (brindle.tasks.start_now)


class AlreadyRequeued(ValueError):
    """Another request already owns the replacement launch."""


ANSWERED_PERMISSION_PANE = "answered-permission-pane"
ANSWERED_QUESTION_PANE = "answered-question-pane"


def request_subagent(row) -> str | None:
    """The Agent-tool subagent a permission_requests row's request came from
    (Claude Code's agent_id, kept in its request JSON), or None: the main thread."""
    try:
        subagent = json.loads(row["request"]).get("subagent")
    except (ValueError, TypeError, AttributeError):
        return None
    return subagent if isinstance(subagent, str) and subagent else None


WAITER_CLAIM = "waiter-claim:"   # agent_marks kind prefix, then the waiter's pid (DB.pop_pending)
# agent_marks kind: a supervisor restart under way (brindle.supervisor_state), JSON
# {token, ref, until}. Until ``until`` it holds the supervisor's queue (DB.pop_pending):
# mail waits for the fresh session instead of waking the one about to stop.
RESTART_HOLD = "supervisor-restart"
MERGE_NOTICE = "pipeline-merge-notified"
CLAUDE_LAUNCH = "claude-launch"
ARGV_PENDING = "pending:"
ARGV_HOOK_SEEN = ARGV_PENDING + "hook:"
ARGV_PROMPT_SUBMITTED = ARGV_HOOK_SEEN + "submit:"
NATIVE_RECOVERY = "native-credential-recovery"
NATIVE_STOP_EVENT = "native-stop-event"
RESULT_EVENT_CHARS = 2000   # of a result carried in its "agent.result" event


def _restart_holds(c: sqlite3.Connection, agent_id: str, now: float | None = None) -> bool:
    """Whether a restart that hasn't expired holds ``agent_id``'s queue."""
    row = c.execute("SELECT value FROM agent_marks WHERE agent_id=? AND kind=?",
                    (agent_id, RESTART_HOLD)).fetchone()
    if row is None:
        return False
    try:
        return float(json.loads(row["value"])["until"]) > (time.time() if now is None else now)
    except (ValueError, TypeError, KeyError):
        return False


INBOX_SEND = "inbox-send:"   # agent_marks kind prefix, then the message id: a direct inbox send under way
INBOX_SEND_EXPIRES = 120.0   # seconds after which such a mark is a dead sender's, holding nothing


def _deliveries_in_flight(c: sqlite3.Connection, agent_id: str, now: float | None = None) -> bool:
    """Whether mail to ``agent_id`` is part way to it: a pane delivery typing
    it, a waiter that took it and hasn't finished handing it over, or a
    direct inbox send (DB.claim_delivery) that hasn't finished."""
    if (_pane_delivery_message(c, agent_id) is not None
            or c.execute(f"SELECT 1 FROM agent_marks WHERE agent_id=? AND kind LIKE '{WAITER_CLAIM}%' LIMIT 1",
                         (agent_id,)).fetchone() is not None):
        return True
    now = time.time() if now is None else now
    for row in c.execute(f"SELECT value FROM agent_marks WHERE agent_id=? AND kind LIKE '{INBOX_SEND}%'",
                         (agent_id,)):
        try:
            if now - float(json.loads(row["value"])["at"]) < INBOX_SEND_EXPIRES:
                return True
        except (ValueError, TypeError, KeyError):
            continue
    return False


def _pane_delivery_message(c: sqlite3.Connection, agent_id: str) -> int | None:
    """The id of the message ``agent_id``'s pane-delivery mark is typing in,
    while that message is still there. A mark whose message is gone (a
    notice read_held dropped) holds nothing back: left blocking, it stopped
    every later message, the person's too, on every path."""
    row = c.execute("SELECT value FROM agent_marks WHERE agent_id=? AND kind='pane-delivery'",
                    (agent_id,)).fetchone()
    if row is None:
        return None
    try:
        message_id = json.loads(row["value"]).get("message_id")
    except (ValueError, AttributeError):
        return None
    found = c.execute("SELECT 1 FROM inbox WHERE id=? AND agent_id=?", (message_id, agent_id)).fetchone()
    return message_id if found else None


def _load(cls, row):
    """Build ``cls`` from a row, ignoring columns this version doesn't know.
    A newer brindle may have added columns; an older brindle reading the same
    ~/.brindle database must not crash on them."""
    return _load_all(cls, [row])[0]


def _load_all(cls, rows) -> list:
    """``_load`` for the rows of one query, which share their columns: those are
    matched to ``cls`` once, not once per row (the agents table is read whole, often)."""
    rows = list(rows)
    if not rows:
        return []
    names = {f.name for f in fields(cls)}
    known = [k for k in rows[0].keys() if k in names]
    return [cls(**{k: row[k] for k in known}) for row in rows]


# Tasks as everything but this module's own writes should read them: an
# interrupted launch (task_interruptions) is stored as 'starting'.
_TASK_ROWS = ("SELECT t.*, i.task_id IS NOT NULL AS interrupted, i.forced AS interrupted_forced "
              "FROM tasks t LEFT JOIN task_interruptions i ON i.task_id=t.id")
_TASK_STATE = "CASE WHEN i.task_id IS NULL THEN t.state ELSE 'interrupted' END"
_INTERRUPTED = "state='starting' AND id IN (SELECT task_id FROM task_interruptions)"


def _load_task(row) -> Task:
    task = _load(Task, row)
    if row["interrupted"]:
        task.state, task.forced = "interrupted", row["interrupted_forced"]
    return task


def _path_key(text: str | None) -> str | None:
    return None if text is None else paths.key(text)


# SQL that compares a folder column by paths.key on Windows, so a row stored in
# another spelling (git's C:/..., a lower-case drive, from before folders were
# kept in one) still matches; and the value to compare it with.
_same_path = paths.sql_same
_path_arg = paths.sql_arg


def _columns(conn: sqlite3.Connection) -> dict[str, frozenset[str]]:
    tables = [r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")]
    return {t: frozenset(r[1] for r in conn.execute(f'PRAGMA table_info("{t}")')) for t in tables}


@functools.cache
def _declared_columns() -> dict[str, frozenset[str]]:
    """The columns this version's schema and migrations give each table."""
    db = DB(":memory:")
    try:
        return _columns(db.conn)
    finally:
        db.conn.close()


def migrated_by_newer() -> bool:
    """Whether the on-disk schema is incompatible with this version's writes."""
    return migration_incompatibility() is not None


def migration_incompatibility() -> str | None:
    """Describe incompatible schema changes without running setup/migrations.

    Extra tables and columns that can be omitted on insert are harmless.
    Missing declared columns or extra required columns prevent correct writes.
    A newer user_version is an explicit compatibility boundary regardless of
    columns. No database yet means no incompatibility.
    """
    try:
        conn = sqlite3.connect(db_path().resolve().as_uri() + "?mode=ro", uri=True)
    except sqlite3.Error:
        return None
    try:
        issues = []
        version = conn.execute("PRAGMA user_version").fetchone()[0]
        if version > SCHEMA_VERSION:
            issues.append(f"user_version {version} exceeds supported {SCHEMA_VERSION}")
        for table, declared in _declared_columns().items():
            quoted = table.replace('"', '""')
            columns = list(conn.execute(f'PRAGMA table_info("{quoted}")'))
            missing = declared - {r[1] for r in columns}
            required = {r[1] for r in columns if r[1] not in declared and r[3] and r[4] is None}
            if missing:
                issues.append(f"missing columns in {table}: {', '.join(sorted(missing))}")
            if required:
                issues.append(f"extra NOT NULL columns without defaults in {table}: {', '.join(sorted(required))}")
        return "; ".join(issues) or None
    except sqlite3.Error:
        return None
    finally:
        conn.close()


# Each database file this process has set up (schema and migrations), with
# SQLite's schema_version as it left it. A DB() of that file whose schema is
# still exactly that skips the setup: the daemon opens one per request, and the
# setup's ~60 schema reads made a burst of reads (the app's per-repo
# GET /sessions) queue for a fifth of a second each.
_set_up: dict[str, int] = {}


_BUSY_WAIT = 30.0     # seconds a statement waits for another connection's lock
_NO_BUSY_WAIT = 0.0


class _Connection(sqlite3.Connection):
    """A connection that closes itself, quietly, once nothing uses it. A DB
    is often just dropped (the daemon opens one per request). Python 3.13+
    warns about a dropped open connection, with the connection as the
    warning's ``source``, and whoever keeps that warning (pytest keeps every
    recorded warning for its session) keeps it open: its fds, and SQLite's
    parked fds of every other connection closed on the same file since.
    Opened with ``check_same_thread=False``: the thread that drops it (a
    request's DB made on a worker thread) must be able to close it."""

    def __del__(self) -> None:
        try:
            self.close()
        except sqlite3.Error:
            super().__del__()   # sqlite3's own finalizer still closes it


def adopt_visual_grants(c: sqlite3.Connection, root: str | None = None) -> None:
    """Move legacy grants into the scoped table, in the caller's write transaction."""
    # Keep the legacy table available to installed helpers that use the same database.
    where, params = ("WHERE root_id=?", (root,)) if root is not None else ("", ())
    rows = c.execute(f"DELETE FROM visual_grants {where} RETURNING root_id, remaining, explicit, scope", params)
    for row in rows.fetchall():
        if row["remaining"] <= 0:
            continue
        source = f"grant:{row['scope']}"
        c.execute("UPDATE visual_person_words SET source=NULL WHERE root_id=? AND source=?", (row["root_id"], source))
        c.execute("INSERT INTO visual_scoped_grants (root_id, remaining, explicit, scope) VALUES (?,?,?,?) "
                  "ON CONFLICT(root_id, scope) DO UPDATE SET remaining=excluded.remaining, explicit=excluded.explicit",
                  tuple(row))
        c.execute("UPDATE visual_person_words SET source=? WHERE root_id=? AND source='grant'", (source, row["root_id"]))


# How many read-only connections (DB.reader) the process may have open at once,
# lent and kept together. The local read lane (routes_read.LocalReadLane) has as
# many slots, so its reads never wait here; the few readers outside it (the
# usable-CLI refresh, the idle-exit check) wait for one to come back.
READERS = 6

_Held = tuple[tuple[int, int] | None, sqlite3.Connection]


class _Readers:
    """The read-only connections DB.reader lends, by file: each to one request
    at a time (whatever thread serves it), back at ``done()``. At most
    ``READERS`` are open at once; a reader asked for while that many are lent
    waits for one to come back. They live only while reads are in flight: when
    the last one comes back, every kept connection is closed. One left open at
    rest would hold its SQLite lock on the file, and while any connection of
    this process holds one, SQLite parks the fd of every other connection that
    closes (it can't close it without dropping that lock) instead of closing
    it, so the daemon's open files would sit at its busiest moment for good."""

    def __init__(self) -> None:
        self.changed = threading.Condition()
        self.pid = os.getpid()
        self.idle: dict[str, list[_Held]] = {}
        self.lent = 0
        self.waiting = 0    # takers waiting for a reader to come back

    def take(self, p: str) -> _Held | None:
        """Lend one more, waiting while ``READERS`` are lent: a kept
        connection to ``p``, or None for the caller to open one (a kept one to
        another file is closed if that one would be past the limit)."""
        if self.pid != os.getpid():     # a fork child's inherited ones aren't its own
            self.__init__()
        with self.changed:
            if self.lent >= READERS:
                self.waiting += 1
                self.changed.notify_all()   # whoever watches the queue (a test) sees this one wait
                self.changed.wait_for(lambda: self.lent < READERS)
                self.waiting -= 1
            self.lent += 1
            kept = self.idle.get(p)
            if kept:
                return kept.pop()
            # Closed before the lock is let go, so no other open overlaps them.
            excess = self.lent + sum(len(each) for each in self.idle.values()) - READERS
            for each in self.idle.values():
                while each and excess > 0:
                    each.pop()[1].close()
                    excess -= 1
        return None

    def give_back(self, p: str, held: _Held | None) -> None:
        """``held`` (None: the lend failed before a connection) has come back."""
        if self.pid != os.getpid():
            return      # the parent's: not ours to keep or close
        with self.changed:
            self.lent -= 1
            if held is not None:
                self.idle.setdefault(p, []).append(held)
            if self.lent == 0:      # closed before the lock is let go, so no new open overlaps them
                for each in self.idle.values():
                    for _, conn in each:
                        conn.close()
                self.idle = {}
            self.changed.notify_all()   # notify() could wake a watcher instead of a taker


_readers = _Readers()


def _file_id(path: str) -> tuple[int, int] | None:
    try:
        st = os.stat(path)
    except OSError:
        return None
    return st.st_dev, st.st_ino


class DB:
    _reads_only = False         # a DB.reader(): its connection refuses writes
    _writer: "DB | None" = None   # the plain DB a reader's writes went to, until done()
    _lease: "weakref.finalize | None" = None   # gives a reader's connection back, once

    @classmethod
    def reader(cls, path: str | None = None) -> "DB":
        """A read-only connection to the database at ``path``, as a DB, lent
        until ``done()``: one another read gave back while reads were in
        flight, else a new one (set up, as any DB() is). Overlapping reads,
        the app's bursts, so share a few connections instead of each opening
        one and SQLite parsing the schema again. While ``READERS`` are lent it
        waits for one to come back, so never ask for a second one before
        ``done()`` on the first. ``PRAGMA query_only`` makes SQLite refuse any
        write on it: what a read path writes goes through ``writer``. Each
        statement commits on its own (no transaction is left open between
        calls), so every read sees what was committed before it. Never close
        its connection: call ``done()`` when the request ends (one dropped
        without it is given back when it is collected)."""
        p = str(path) if path is not None else str(db_path())
        if p in (":memory:", ""):      # "" is a temporary database: no file, so no identity to check
            raise ValueError("a reader needs a database file")
        held = _readers.take(p)
        try:
            if held is not None and held[0] != _file_id(p):  # the file there was replaced
                held[1].close()
                held = None
            if held is None:
                held = cls._open_reader(p)
        except BaseException:
            _readers.give_back(p, None)
            raise
        db = object.__new__(cls)
        db.path, db.conn, db._reads_only = p, held[1], True
        db._lease = weakref.finalize(db, _readers.give_back, p, held)
        db._lease.atexit = False
        return db

    @classmethod
    def _open_reader(cls, p: str) -> tuple[tuple[int, int] | None, sqlite3.Connection]:
        """A new read-only connection to the file at ``p``, with that file's
        identity. A file replaced while the connection opened could be either
        one, so that connection is closed and another opened. So is one that
        made the file: the file it made may have been replaced already, and
        the next open has an identity to check."""
        while True:
            before = _file_id(p)
            conn = cls(p).conn
            if before is not None and before == _file_id(p):
                conn.execute("PRAGMA query_only=ON")
                return before, conn
            conn.close()

    @property
    def writer(self) -> "DB":
        """Where this DB's writes go: itself, or for a reader a plain DB()
        opened at its first write and closed by ``done()``."""
        if not self._reads_only:
            return self
        if self._writer is None:
            self._writer = DB(self.path)
        return self._writer

    def done(self) -> None:
        """A reader's request has ended: close the DB its writes opened and
        give its connection back, for a read still in flight to reuse (closed
        once none is). Calling it again does nothing."""
        writer, self._writer = self._writer, None
        try:
            if writer is not None:
                writer.conn.close()
        finally:
            if self._lease is not None:
                self._lease()       # a finalize runs once: a second done() does nothing

    def __init__(self, path: str | None = None) -> None:
        p = str(path) if path is not None else str(db_path())
        if p != ":memory:":
            Path(p).parent.mkdir(parents=True, exist_ok=True)
        self.path = p
        self.conn = sqlite3.connect(p, timeout=_BUSY_WAIT, isolation_level=None, check_same_thread=False,
                                    factory=_Connection)
        self.conn.row_factory = sqlite3.Row
        self.conn.create_function("path_key", 1, _path_key, deterministic=True)
        try:
            self.conn.execute("PRAGMA foreign_keys=ON")
            # With WAL, NORMAL syncs the log at checkpoints, not at every commit: SQLite's recommended
            # pairing. No corruption either way; a power cut can lose the last commits, which recovery
            # rebuilds from tmux. FULL cost 2.2 ms a commit on Windows (0.03 with NORMAL), 0.04 on a Mac
            # (0.007): scripts/windows/test-sqlite-sync.md. A connection's own setting, so set on every open.
            self.conn.execute("PRAGMA synchronous=NORMAL")
            # SQLite trims the WAL to 8 MiB when it can reset the log.
            self.conn.execute("PRAGMA journal_size_limit=8388608")
            version = self._user_version()
            if self._schema_is_current(version):
                self._enforce_permissions()     # SQLite makes its -wal and -shm files afresh
                return
            # Serialize schema setup across processes. Read the version and migration
            # columns while holding the lock, after any previous opener has finished.
            lock = (filelock.locked(f"{Path(p).resolve()}.migrate.lock")
                    if p and p != ":memory:" else nullcontext())
            with lock:
                self._setup_schema()
        except BaseException:
            self.conn.close()
            raise

    def _user_version(self) -> int:
        version = self.conn.execute("PRAGMA user_version").fetchone()[0]
        if version > SCHEMA_VERSION:
            raise RuntimeError("This database was written by a newer brindle. Update brindle.")
        return version

    def _schema_is_current(self, version: int) -> bool:
        cached = _set_up.get(self.path)
        return (version == SCHEMA_VERSION and cached is not None
                and self.conn.execute("PRAGMA schema_version").fetchone()[0] == cached)

    def _setup_schema(self) -> None:
        version = self._user_version()
        if self._schema_is_current(version):
            self._enforce_permissions()
            return
        if self.path != ":memory:" and self.conn.execute("PRAGMA page_count").fetchone()[0] == 0:
            # This must precede both WAL mode and the first table. Existing
            # databases switch only through the explicit compact command.
            self.conn.execute("PRAGMA auto_vacuum=INCREMENTAL")
        self.conn.execute("PRAGMA journal_mode=WAL")
        # Batch the schema of a new database to avoid a disk sync per statement.
        # An existing schema keeps the statements apart to avoid taking a SQLite write lock on open.
        self.conn.executescript(f"BEGIN IMMEDIATE;\n{SCHEMA}\nCOMMIT;" if version < SCHEMA_VERSION else SCHEMA)
        self._enforce_permissions()
        self._migrate()
        # Mark the upgrade only after all required migrations succeed.
        if version < SCHEMA_VERSION:
            self.conn.execute(f"PRAGMA user_version={SCHEMA_VERSION}")
        if self.path and self.path != ":memory:":
            _set_up[self.path] = self.conn.execute("PRAGMA schema_version").fetchone()[0]

    def reclaim_free_pages(self) -> None:
        """Return up to 128 already-free pages to the filesystem."""
        if (self.conn.execute("PRAGMA auto_vacuum").fetchone()[0] == 2
                and self.conn.execute("PRAGMA freelist_count").fetchone()[0]):
            # Stepping the pragma to completion reclaims the whole batch.
            self.conn.execute("PRAGMA incremental_vacuum(128)").fetchall()
            # Apply the truncation to the main file without waiting for readers.
            self.conn.execute("PRAGMA wal_checkpoint(PASSIVE)").fetchone()

    def _enforce_permissions(self) -> None:
        if self.path == ":memory:":
            return
        import stat

        from brindle import private_file
        base = str(self.path)
        for target in (base, base + "-wal", base + "-shm"):
            try:
                mode = os.stat(target).st_mode
                if private_file.WINDOWS or stat.S_IMODE(mode) != 0o600:
                    private_file.restrict_file(target)
            except OSError:
                pass


    @staticmethod
    def _agent_waits_needs_migration(c: sqlite3.Connection) -> bool:
        info = list(c.execute("PRAGMA table_info(agent_waits)"))
        if not info:
            return False
        cols = {r["name"] for r in info}
        kind_is_pk = any(r["name"] == "kind" and r["pk"] for r in info)
        required = {
            "agent_id", "kind", "description", "command", "task_ids", "task_types",
            "output_path", "pid", "until_ts", "path", "since", "last_cpu", "last_size",
            "last_mtime", "last_progress_at", "last_output_at", "exited_at",
            "checked_at", "alerted_at", "job_id",
        }
        if kind_is_pk or not required.issubset(cols):
            return True
        fks = list(c.execute("PRAGMA foreign_key_list(agent_waits)"))
        return not any(r["table"] == "jobs" and r["from"] == "job_id" for r in fks)

    @staticmethod
    def _agent_waits_triggers_valid(c: sqlite3.Connection) -> bool:
        rows = c.execute(
            "SELECT name, sql FROM sqlite_master WHERE type='trigger' "
            "AND name IN ('agents_clear_waits_before_delete', 'workspaces_clear_waits_before_delete')"
        ).fetchall()
        if len(rows) != 2:
            return False
        return not any("agent_waits_old" in (r["sql"] or "") for r in rows)

    @staticmethod
    def _install_agent_waits_triggers(c: sqlite3.Connection) -> None:
        c.execute("DROP TRIGGER IF EXISTS agents_clear_waits_before_delete")
        c.execute("DROP TRIGGER IF EXISTS workspaces_clear_waits_before_delete")
        c.execute("DROP TRIGGER IF EXISTS jobs_retain_while_referenced")
        for stmt in _AGENT_WAITS_TRIGGER_STATEMENTS:
            c.execute(stmt)

    def _migrate_team_chat_f3(self) -> None:
        """Team chat f3 (spec.md 5.5): the outbox carries every kind of write that leaves the machine
        in order; each row is a plan's change ('plan', every row written before this) or a chat
        kind's ('chat', 'session', 'request', 'file', 'decision')."""
        if "kind" not in {r["name"] for r in self.conn.execute("PRAGMA table_info(plan_outbox)")}:
            with self.tx() as c:
                if "kind" not in {r["name"] for r in c.execute("PRAGMA table_info(plan_outbox)")}:
                    c.execute("ALTER TABLE plan_outbox ADD COLUMN kind TEXT NOT NULL DEFAULT 'plan'")
        # Older clients kept refused automatic updates even after the organization was forgotten.
        # Probe first so opening a clean database does not require the writer lock.
        stale = "kind='session' AND state='refused' AND tail IN ('/status','/log') AND payload!='{}'"
        if self.conn.execute(f"SELECT 1 FROM plan_outbox WHERE {stale} LIMIT 1").fetchone():
            self.conn.execute(f"UPDATE plan_outbox SET payload='{{}}' WHERE {stale}")
        # Nothing from a conversation is delivered into a session: what an earlier version queued from one is
        # dropped. Its header tells it from an accepted work request, which also has a ``remote:`` sender.
        mail = ("delivered_at IS NULL AND substr(sender_id, 1, 7)='remote:'"
                " AND substr(body, 1, 10)='[team chat'")
        if self.conn.execute(f"SELECT 1 FROM inbox WHERE {mail} LIMIT 1").fetchone():
            self.conn.execute(f"DELETE FROM inbox WHERE {mail}")

    _CHAT_FTS_TRIGGERS = (
        # The search index of the device cache (spec.md 5.4): a message's text, kept in step with its
        # row in the same transaction, keyed by the row's rowid. A deleted (emptied) row has no entry.
        "CREATE TRIGGER IF NOT EXISTS chat_messages_fts_in AFTER INSERT ON chat_messages "
        "WHEN new.kind='message' AND new.message!='' BEGIN "
        "INSERT INTO chat_fts (rowid, text, org, conv, thread, seq) VALUES "
        "(new.rowid, coalesce(json_extract(new.message, '$.text'), ''), new.org, new.conv, new.thread, new.seq); END",
        "CREATE TRIGGER IF NOT EXISTS chat_messages_fts_out AFTER DELETE ON chat_messages BEGIN "
        "DELETE FROM chat_fts WHERE rowid=old.rowid; END",
        "CREATE TRIGGER IF NOT EXISTS chat_messages_fts_up AFTER UPDATE OF message, kind ON chat_messages BEGIN "
        "DELETE FROM chat_fts WHERE rowid=old.rowid; "
        "INSERT INTO chat_fts (rowid, text, org, conv, thread, seq) "
        "SELECT new.rowid, coalesce(json_extract(new.message, '$.text'), ''), new.org, new.conv, new.thread, new.seq "
        "WHERE new.kind='message' AND new.message!=''; END",
    )

    def _migrate_team_chat_c1(self) -> None:
        """Team chat c1 (spec.md 5.4): replies get a key of their own in ``chat_messages`` (the column
        ``thread``), and ``chat_fts`` indexes the cached messages' text for search on the device."""
        def keyed() -> bool:
            return any(r["name"] == "thread" for r in self.conn.execute("PRAGMA table_info(chat_messages)"))

        if not keyed():
            with self.tx() as c:
                if not any(r["name"] == "thread" for r in c.execute("PRAGMA table_info(chat_messages)")):
                    cols = ("org, conv, seq, root, thread_seq, id, by_kind, by_sub, at, kind, message, deleted")
                    c.execute("ALTER TABLE chat_messages RENAME TO chat_messages_f3")
                    c.execute("DROP INDEX IF EXISTS chat_messages_at")
                    c.execute("CREATE TABLE chat_messages (org TEXT NOT NULL, conv TEXT NOT NULL, "
                              "thread INTEGER NOT NULL DEFAULT 0, seq INTEGER NOT NULL, root INTEGER, "
                              "thread_seq INTEGER, id TEXT NOT NULL DEFAULT '', by_kind TEXT NOT NULL DEFAULT '', "
                              "by_sub TEXT NOT NULL DEFAULT '', at INTEGER NOT NULL DEFAULT 0, "
                              "kind TEXT NOT NULL DEFAULT '', message TEXT NOT NULL DEFAULT '', "
                              "deleted INTEGER NOT NULL DEFAULT 0, PRIMARY KEY (org, conv, thread, seq))")
                    # Every f3 row came from a conversation's own log.
                    c.execute(f"INSERT INTO chat_messages ({cols}) SELECT {cols} FROM chat_messages_f3")
                    c.execute("DROP TABLE chat_messages_f3")
                    c.execute("CREATE INDEX IF NOT EXISTS chat_messages_at ON chat_messages (org, at)")
        if self._has_schema_object("chat_fts"):
            return
        try:   # search on the device needs FTS5: a SQLite built without it still opens, and finds nothing
            with self.tx() as c:
                if c.execute("SELECT 1 FROM sqlite_master WHERE name='chat_fts'").fetchone() is None:
                    c.execute("CREATE VIRTUAL TABLE chat_fts USING fts5("
                              "text, org UNINDEXED, conv UNINDEXED, thread UNINDEXED, seq UNINDEXED)")
                    for stmt in self._CHAT_FTS_TRIGGERS:
                        c.execute(stmt)
                    c.execute("INSERT INTO chat_fts (rowid, text, org, conv, thread, seq) "
                              "SELECT rowid, coalesce(json_extract(message, '$.text'), ''), org, conv, thread, seq "
                              "FROM chat_messages WHERE kind='message' AND message!=''")
        except sqlite3.OperationalError:
            pass

    def _migrate_reaction_rereads(self) -> None:
        """An older version kept `reaction` events without owing their messages a read: owe it once."""
        def missing(c):
            return all(r["name"] != "rereads_reactions" for r in c.execute("PRAGMA table_info(chat_convs)"))

        if missing(self.conn):
            with self.tx() as c:
                if missing(c):
                    c.execute("ALTER TABLE chat_convs ADD COLUMN rereads_reactions INTEGER NOT NULL DEFAULT 1")
                    c.execute("INSERT OR IGNORE INTO chat_rereads (org, conv, root, target) "
                              "SELECT org, conv, COALESCE(root, 0), json_extract(message, '$.target') FROM chat_messages "
                              "WHERE kind='reaction' AND thread=0 AND message<>'' "
                              "AND json_type(message, '$.target')='integer'")

    def _migrate_agent_waits(self) -> None:
        if self._agent_waits_needs_migration(self.conn):
            self.conn.execute("PRAGMA foreign_keys=OFF")
            try:
                with self.tx() as c:
                    if self._agent_waits_needs_migration(c):
                        old_info = list(c.execute("PRAGMA table_info(agent_waits)"))
                        old_cols = {r["name"] for r in old_info}
                        c.execute("DROP TRIGGER IF EXISTS agents_clear_waits_before_delete")
                        c.execute("DROP TRIGGER IF EXISTS workspaces_clear_waits_before_delete")
                        c.execute("DROP TRIGGER IF EXISTS jobs_retain_while_referenced")
                        c.execute("DROP INDEX IF EXISTS idx_agent_waits_job_id")
                        c.execute("ALTER TABLE agent_waits RENAME TO agent_waits_old")
                        c.execute(_AGENT_WAITS_SCHEMA)

                        # Preserve any declared waits from a composite-key table when
                        # another active wait occupies the single-key agent_waits row.
                        for d_row in c.execute(
                            "SELECT * FROM agent_waits_old WHERE kind='declared'"
                        ).fetchall():
                            aid = d_row["agent_id"]
                            payload = json.dumps({
                                "description": d_row["description"],
                                "command": d_row["command"] if "command" in old_cols else None,
                                "pid": d_row["pid"] if "pid" in old_cols else None,
                                "until": d_row["until_ts"] if "until_ts" in old_cols else None,
                                "path": d_row["path"] if "path" in old_cols else None,
                                "since": float(d_row["since"]),
                                "alerted_at": d_row["alerted_at"] if "alerted_at" in old_cols else None,
                                "note": (d_row["command"] if "command" in old_cols and d_row["command"] else d_row["description"]) or "",
                            })
                            c.execute(
                                "INSERT OR REPLACE INTO agent_marks (agent_id, kind, value) VALUES (?, ?, ?)",
                                (aid, DECLARED_WAIT_MARK, payload),
                            )

                        def expr(col: str, fallback: str = "NULL") -> str:
                            return col if col in old_cols else fallback

                        progress_expr = "COALESCE(last_progress_at, since)" if "last_progress_at" in old_cols else "since"
                        output_expr = "COALESCE(last_output_at, since)" if "last_output_at" in old_cols else "since"
                        job_expr = (
                            "CASE WHEN job_id IN (SELECT id FROM jobs) THEN job_id ELSE NULL END"
                            if "job_id" in old_cols else "NULL"
                        )
                        c.execute(
                            "INSERT OR REPLACE INTO agent_waits ("
                            "agent_id, kind, description, command, task_ids, task_types, output_path, "
                            "pid, until_ts, path, since, last_cpu, last_size, last_mtime, "
                            "last_progress_at, last_output_at, exited_at, checked_at, alerted_at, job_id"
                            ") SELECT "
                            f"agent_id, kind, description, {expr('command')}, {expr('task_ids')}, "
                            f"{expr('task_types')}, {expr('output_path')}, {expr('pid')}, {expr('until_ts')}, "
                            f"{expr('path')}, since, {expr('last_cpu')}, {expr('last_size')}, {expr('last_mtime')}, "
                            f"{progress_expr}, {output_expr}, {expr('exited_at')}, {expr('checked_at')}, "
                            f"{expr('alerted_at')}, {job_expr} "
                            "FROM agent_waits_old "
                            "ORDER BY CASE kind WHEN 'declared' THEN 0 WHEN 'background' THEN 1 WHEN 'job' THEN 2 ELSE 0 END ASC"
                        )
                        c.execute("DROP TABLE agent_waits_old")
                        c.execute(
                            "CREATE INDEX IF NOT EXISTS idx_agent_waits_job_id "
                            "ON agent_waits (job_id) WHERE job_id IS NOT NULL"
                        )
                        self._install_agent_waits_triggers(c)
            finally:
                self.conn.execute("PRAGMA foreign_keys=ON")
        if not self._has_schema_object("idx_agent_waits_job_id"):
            with self.tx() as c:
                c.execute(
                    "CREATE INDEX IF NOT EXISTS idx_agent_waits_job_id "
                    "ON agent_waits (job_id) WHERE job_id IS NOT NULL"
                )
        if not self._agent_waits_triggers_valid(self.conn):
            with self.tx() as c:
                if not self._agent_waits_triggers_valid(c):
                    self._install_agent_waits_triggers(c)

    def _migrate(self) -> None:
        """Bring databases created by older versions up to the current schema."""
        if "root_id" not in {r["name"] for r in self.conn.execute("PRAGMA table_info(repo_model_grants)")}:
            with self.tx() as c:
                # An older grant doesn't say whether it was for every session, so it is asked for again.
                if "root_id" not in {r["name"] for r in c.execute("PRAGMA table_info(repo_model_grants)")}:
                    c.execute("DROP TABLE IF EXISTS repo_model_grants")
                    c.execute(_REPO_MODEL_GRANTS_SCHEMA)
        self._migrate_agent_waits()
        question_columns = {"answer": "TEXT", "reply_after": "INTEGER", "message_id": "INTEGER",
                            "waiting_prompt": "TEXT"}
        if question_columns.keys() - {r["name"] for r in self.conn.execute("PRAGMA table_info(doc_questions)")}:
            with self.tx() as c:
                existing = {r["name"] for r in c.execute("PRAGMA table_info(doc_questions)")}
                for column in sorted(question_columns.keys() - existing):
                    c.execute(f"ALTER TABLE doc_questions ADD COLUMN {column} {question_columns[column]}")
        job_columns = {"kill_claim_id", "wrapper_birth"}
        if not job_columns.issubset({row["name"] for row in self.conn.execute("PRAGMA table_info(jobs)")}):
            with self.tx() as c:
                existing = {row["name"] for row in c.execute("PRAGMA table_info(jobs)")}
                for column in sorted(job_columns - existing):
                    c.execute(f"ALTER TABLE jobs ADD COLUMN {column} TEXT")
        bg_run_cols = {r["name"] for r in self.conn.execute("PRAGMA table_info(background_command_runs)")}
        if bg_run_cols and "max_progress_gap_seconds" not in bg_run_cols:
            with self.tx() as c:
                if "max_progress_gap_seconds" not in {
                    r["name"] for r in c.execute("PRAGMA table_info(background_command_runs)")
                }:
                    c.execute("ALTER TABLE background_command_runs ADD COLUMN max_progress_gap_seconds REAL")
        if not self._has_schema_object("idx_bg_cmd_runs_lookup"):
            with self.tx() as c:
                c.execute(
                    "CREATE INDEX IF NOT EXISTS idx_bg_cmd_runs_lookup "
                    "ON background_command_runs (repo_root, norm_command)"
                )
        outbox_cols = {r["name"] for r in self.conn.execute("PRAGMA table_info(plan_outbox)")}
        if "launch" not in outbox_cols:
            with self.tx() as c:
                if not any(r["name"] == "launch" for r in c.execute("PRAGMA table_info(plan_outbox)")):
                    c.execute("ALTER TABLE plan_outbox ADD COLUMN launch TEXT")
        if "attempted" not in outbox_cols:
            with self.tx() as c:
                c.execute("ALTER TABLE plan_outbox ADD COLUMN attempted INTEGER NOT NULL DEFAULT 0")
                # Older votes and sign-offs did not record a pre-send checkpoint.
                c.execute("UPDATE plan_outbox SET attempted=1 WHERE state='waiting' AND "
                          "(prior_match IS NOT NULL OR tail NOT IN ('/comments','/suggestions'))")
        self._migrate_team_chat_f3()        # after the attempted migration: every row before it is a plan's
        # A delivery pass reads only what is still owed: unsent rows and launches not yet recorded, never the
        # delivered receipts kept beside them. A query uses one of these by repeating its WHERE term as written.
        for name, where in (("plan_outbox_pending", "state!='sent'"), ("plan_outbox_launch", "launch IS NOT NULL")):
            if not self._has_schema_object(name):
                with self.tx() as c:
                    c.execute(f"CREATE INDEX IF NOT EXISTS {name} ON plan_outbox(owner, doc, seq) WHERE {where}")
        self._migrate_team_chat_c1()
        self._migrate_reaction_rereads()
        if not any(r["name"] == "read_revision" for r in self.conn.execute("PRAGMA table_info(chat_convs)")):
            with self.tx() as c:
                if not any(r["name"] == "read_revision" for r in c.execute("PRAGMA table_info(chat_convs)")):
                    c.execute("ALTER TABLE chat_convs ADD COLUMN read_revision INTEGER NOT NULL DEFAULT 0")
        # NULL until a send is acknowledged, or for files cached before thread tracking.
        if not any(r["name"] == "thread" for r in self.conn.execute("PRAGMA table_info(chat_files)")):
            with self.tx() as c:
                if not any(r["name"] == "thread" for r in c.execute("PRAGMA table_info(chat_files)")):
                    c.execute("ALTER TABLE chat_files ADD COLUMN thread INTEGER")
        # When the file was cached (epoch seconds; 0 for rows from before it was kept): the offline retention
        # sweep expires a sent upload by it, as the upload's thread pointer names no file.
        if not any(r["name"] == "at" for r in self.conn.execute("PRAGMA table_info(chat_files)")):
            with self.tx() as c:
                if not any(r["name"] == "at" for r in c.execute("PRAGMA table_info(chat_files)")):
                    c.execute("ALTER TABLE chat_files ADD COLUMN at INTEGER NOT NULL DEFAULT 0")
        # Tables from before the Inbox kept each wait's organization. Their rows can't say whose they are, and one
        # left without an organization would block its design's next request, so they go.
        if not any(r["name"] == "org_id" for r in self.conn.execute("PRAGMA table_info(inbox_revision_waits)")):
            with self.tx() as c:
                if not any(r["name"] == "org_id" for r in c.execute("PRAGMA table_info(inbox_revision_waits)")):
                    c.execute("ALTER TABLE inbox_revision_waits ADD COLUMN org_id TEXT")
                    c.execute("DELETE FROM inbox_revision_waits")
        switch_cols = {r["name"] for r in self.conn.execute("PRAGMA table_info(provider_switches)")}
        if "pause_pending" not in switch_cols:
            self.conn.execute("ALTER TABLE provider_switches ADD COLUMN pause_pending TEXT")
        share_cols = {r["name"] for r in self.conn.execute("PRAGMA table_info(plan_share_threads)")}
        if "delivered_at" not in share_cols:
            self.conn.execute("ALTER TABLE plan_share_threads ADD COLUMN delivered_at REAL")
        thread_cols = {r["name"] for r in self.conn.execute("PRAGMA table_info(plan_threads)")}
        if "author_name" not in thread_cols:
            self.conn.execute("ALTER TABLE plan_threads ADD COLUMN author_name TEXT")
        if "written_name" not in thread_cols:
            # The name the Library wrote on the thread; author_name is the member lookup's.
            self.conn.execute("ALTER TABLE plan_threads ADD COLUMN written_name TEXT")
        if "resolved_by" not in thread_cols:
            self.conn.execute("ALTER TABLE plan_threads ADD COLUMN resolved_by TEXT")
        if "resolved_by_name" not in thread_cols:
            self.conn.execute("ALTER TABLE plan_threads ADD COLUMN resolved_by_name TEXT")
        if "resolved_at" not in thread_cols:
            self.conn.execute("ALTER TABLE plan_threads ADD COLUMN resolved_at REAL")
        for flag in ("question", "from_supervisor"):
            if flag not in thread_cols:
                self.conn.execute(f"ALTER TABLE plan_threads ADD COLUMN {flag} INTEGER NOT NULL DEFAULT 0")
        if "failed_question_id" not in thread_cols:
            self.conn.execute("ALTER TABLE plan_threads ADD COLUMN failed_question_id INTEGER")
        if "origin" not in thread_cols:
            # What made a thread, when that must be found again (an offline edit filed by
            # brindle.pro.live_docs): one thread per origin, written in the thread's own insert.
            self.conn.execute("ALTER TABLE plan_threads ADD COLUMN origin TEXT")
        if not self._has_schema_object("plan_threads_origin"):
            self.conn.execute("CREATE UNIQUE INDEX IF NOT EXISTS plan_threads_origin ON plan_threads(origin)"
                              " WHERE origin IS NOT NULL")
        merge_cols = {r["name"] for r in self.conn.execute("PRAGMA table_info(session_pr_merges)")}
        if "owner" not in merge_cols:
            self.conn.execute("ALTER TABLE session_pr_merges ADD COLUMN owner TEXT")
        if "landed_sha" not in {r["name"] for r in self.conn.execute("PRAGMA table_info(session_pr_merge_heads)")}:
            with self.tx() as c:
                if "landed_sha" not in {r["name"] for r in c.execute("PRAGMA table_info(session_pr_merge_heads)")}:
                    c.execute("ALTER TABLE session_pr_merge_heads ADD COLUMN landed_sha TEXT")
        if "boot" not in {r["name"] for r in self.conn.execute("PRAGMA table_info(plan_releases)")}:
            self.conn.execute("ALTER TABLE plan_releases ADD COLUMN boot TEXT")
        input_cols = {r["name"] for r in self.conn.execute("PRAGMA table_info(visual_input_state)")}
        if "observer" not in input_cols:
            self.conn.execute("ALTER TABLE visual_input_state ADD COLUMN observer INTEGER NOT NULL DEFAULT 0")
            self.conn.execute("UPDATE visual_input_state SET observer=generation")
        if "invalidated_at" not in input_cols:
            self.conn.execute("ALTER TABLE visual_input_state ADD COLUMN invalidated_at REAL NOT NULL DEFAULT 0")
        if "offer" not in {r["name"] for r in self.conn.execute("PRAGMA table_info(visual_plan_asks)")}:
            self.conn.execute("ALTER TABLE visual_plan_asks ADD COLUMN offer INTEGER NOT NULL DEFAULT 0")
        self._migrate_visual_grants()
        self._migrate_plan_grants()
        visual_cols = {r["name"] for r in self.conn.execute("PRAGMA table_info(visuals)")}
        if "choices" not in visual_cols:
            self.conn.execute("ALTER TABLE visuals ADD COLUMN choices TEXT")
        if "dismissed_rev" not in visual_cols:
            self.conn.execute("ALTER TABLE visuals ADD COLUMN dismissed_rev INTEGER NOT NULL DEFAULT 0")
        if "answered_in_chat_rev" not in visual_cols:
            self.conn.execute("ALTER TABLE visuals ADD COLUMN answered_in_chat_rev INTEGER NOT NULL DEFAULT 0")
        if "consented_by" not in visual_cols:
            self.conn.execute("ALTER TABLE visuals ADD COLUMN consented_by TEXT")
        self._migrate_kept_visual_versions()
        plan_cols = {r["name"] for r in self.conn.execute("PRAGMA table_info(plans)")}
        for col in ("ask", "approval_notice"):
            if col not in plan_cols:
                self.conn.execute(f"ALTER TABLE plans ADD COLUMN {col} TEXT")
        if "title" not in {r["name"] for r in self.conn.execute("PRAGMA table_info(plan_revisions)")}:
            self.conn.execute("ALTER TABLE plan_revisions ADD COLUMN title TEXT")
        work_cols = {r["name"] for r in self.conn.execute("PRAGMA table_info(plan_task_work)")}
        for col in ("handed_on", "pushed"):
            if col not in work_cols:
                self.conn.execute(f"ALTER TABLE plan_task_work ADD COLUMN {col} TEXT")
        if "landed" not in {r["name"] for r in self.conn.execute("PRAGMA table_info(plan_card_completions)")}:
            self.conn.execute("ALTER TABLE plan_card_completions ADD COLUMN landed TEXT")
        share_cols = {r["name"] for r in self.conn.execute("PRAGMA table_info(plan_shares)")}
        for col, kind in (("org_id", "TEXT"), ("lapsed_at", "REAL"), ("unconfirmed", "TEXT"),
                          ("approve_wanted", "TEXT"), ("approve_refused", "TEXT"), ("access_refused", "TEXT"),
                          ("names_pending", "TEXT"), ("text_refused", "INTEGER"), ("text_refused_code", "TEXT"),
                          ("text_refused_rev", "INTEGER"), ("text_refused_size", "INTEGER"),
                          ("text_next_attempt", "REAL")):
            if col not in share_cols:
                self.conn.execute(f"ALTER TABLE plan_shares ADD COLUMN {col} {kind}")
        if "review_asked" not in share_cols:
            self.conn.execute("ALTER TABLE plan_shares ADD COLUMN review_asked INTEGER NOT NULL DEFAULT 0")
            # What these shares saw before it was kept is unknown: nothing may be assumed unreviewed.
            self.conn.execute("UPDATE plan_shares SET review_asked=1")
        self.migrate_plan_versions()        # after the plans, plan_revisions and plan_shares columns above
        self.migrate_automatic_shipped()
        for name in {"as_built_commit", "as_built_by"} - {
                r["name"] for r in self.conn.execute("PRAGMA table_info(plan_versions)")}:
            self.conn.execute(f"ALTER TABLE plan_versions ADD COLUMN {name} TEXT")
        if "note" not in {r["name"] for r in self.conn.execute("PRAGMA table_info(plan_comparisons)")}:
            self.conn.execute("ALTER TABLE plan_comparisons ADD COLUMN note TEXT")
        if "tip" not in {r[1] for r in self.conn.execute("PRAGMA table_info(retained_plan_refs)")}:
            self.conn.execute("ALTER TABLE retained_plan_refs ADD COLUMN tip TEXT")
        self.migrate_reviewed_drafts()     # after the versions it gives frozen plans
        save_cols = {r["name"] for r in self.conn.execute("PRAGMA table_info(plan_library_saves)")}
        if not {"local_version", "accepted_version"} <= save_cols:
            # Preserve the saved revision on upgrade. Its number was never sent, so one is still owed.
            with self.tx() as c:
                save_cols = {r["name"] for r in c.execute("PRAGMA table_info(plan_library_saves)")}
                if "accepted_version" not in save_cols:
                    c.execute("ALTER TABLE plan_library_saves ADD COLUMN accepted_version INTEGER")
                if "local_version" not in save_cols:
                    c.execute("ALTER TABLE plan_library_saves ADD COLUMN local_version INTEGER")
        if "version" not in {r["name"] for r in self.conn.execute("PRAGMA table_info(plan_share_revs)")}:
            with self.tx() as c:
                if "version" not in {r["name"] for r in c.execute("PRAGMA table_info(plan_share_revs)")}:
                    c.execute("ALTER TABLE plan_share_revs ADD COLUMN version INTEGER")
                    for name in ("insert", "update"):
                        c.execute(f"DROP TRIGGER IF EXISTS plan_share_revs_{name}")
                    for stmt in _PLAN_SHARE_REVS_TRIGGERS:
                        c.execute(stmt)
        # Older processes can recreate this trigger even after the version column exists.
        self.conn.execute("DROP TRIGGER IF EXISTS plan_share_revs_delete")
        if "reviewers_at_draft" not in {r["name"] for r in self.conn.execute("PRAGMA table_info(plan_shares)")}:
            self.conn.execute("ALTER TABLE plan_shares ADD COLUMN reviewers_at_draft TEXT")
        if "supervisor_peer" not in {r["name"] for r in self.conn.execute("PRAGMA table_info(plan_drafts)")}:
            self.conn.execute("ALTER TABLE plan_drafts ADD COLUMN supervisor_peer INTEGER")
        if "sent_version" not in {r["name"] for r in self.conn.execute("PRAGMA table_info(live_docs)")}:
            self.conn.execute("ALTER TABLE live_docs ADD COLUMN sent_version BLOB")
        if "unsure" not in {r["name"] for r in self.conn.execute("PRAGMA table_info(plan_revision_requests)")}:
            self.conn.execute("ALTER TABLE plan_revision_requests ADD COLUMN unsure INTEGER NOT NULL DEFAULT 0")
        review_cols = {r["name"] for r in self.conn.execute("PRAGMA table_info(reviews)")}
        for col, kind in (("review_slot", "TEXT"), ("reviewer_created_at", "REAL")):
            if col not in review_cols:
                self.conn.execute(f"ALTER TABLE reviews ADD COLUMN {col} {kind}")
        workspace_cols = {r["name"] for r in self.conn.execute("PRAGMA table_info(workspaces)")}
        if "session_root" not in workspace_cols:
            self.conn.execute("ALTER TABLE workspaces ADD COLUMN session_root TEXT")
        if any(r["table"] == "kb_docs" for r in self.conn.execute("PRAGMA foreign_key_list(doc_requests)")):
            # Early local-only requests referenced kb_docs. Keep their ids and
            # titles while allowing server-only references in the same store.
            with self.tx() as c:
                c.execute("ALTER TABLE doc_requests RENAME TO local_doc_requests")
                c.execute("CREATE TABLE doc_requests (id TEXT PRIMARY KEY,"
                          " agent_id TEXT NOT NULL REFERENCES agents(id) ON DELETE CASCADE,"
                          " doc_id BLOB NOT NULL, title TEXT, section TEXT, why TEXT NOT NULL,"
                          " created_at REAL NOT NULL)")
                c.execute("INSERT INTO doc_requests (id, agent_id, doc_id, title, section, why, created_at)"
                          " SELECT r.id, r.agent_id, r.doc_id, d.title,"
                          " r.section, r.why, r.created_at FROM local_doc_requests r"
                          " JOIN kb_docs d ON d.id = r.doc_id")
                c.execute("DROP TABLE local_doc_requests")
        cols = {r["name"] for r in self.conn.execute("PRAGMA table_info(agents)")}
        for table, column, definition in (("session_switches", "paid_workers", "TEXT NOT NULL DEFAULT '[]'"),
                                          ("session_switches", "pending_pause", "TEXT"),
                                          ("session_switches", "source_owner", "TEXT")):
            if column not in {r["name"] for r in self.conn.execute(f"PRAGMA table_info({table})")}:
                with self.tx() as c:
                    if column not in {r["name"] for r in c.execute(f"PRAGMA table_info({table})")}:
                        c.execute(f"ALTER TABLE {table} ADD COLUMN {column} {definition}")
        if cols.intersection({"pinned_provider", "pending_switch"}):
            # Early design builds stored these on the released agents table.
            with self.tx() as c:
                current = {r["name"] for r in c.execute("PRAGMA table_info(agents)")}
                if "pinned_provider" in current:
                    c.execute("INSERT OR IGNORE INTO session_provider_pins (agent_id, provider) "
                              "SELECT id, pinned_provider FROM agents WHERE pinned_provider IS NOT NULL")
                    c.execute("ALTER TABLE agents DROP COLUMN pinned_provider")
                if "pending_switch" in current:
                    c.execute("ALTER TABLE agents DROP COLUMN pending_switch")
        for col, kind in (("status_since", "REAL"), ("task", "TEXT"), ("session_ref", "TEXT"),
                          ("stop_blocked", "INTEGER"), ("headless", "INTEGER"),
                          ("transcript_path", "TEXT"), ("done_when", "TEXT"),
                          ("dismissed_at", "REAL"), ("stuck_noted", "REAL"),
                          ("inbox_socket", "TEXT"), ("inbox_token", "TEXT"),
                          ("pipeline", "TEXT"), ("pipeline_rounds", "INTEGER")):
            if col not in cols:
                self.conn.execute(f"ALTER TABLE agents ADD COLUMN {col} {kind}")
        for col, kind in (("review_sha", "TEXT"), ("unreported_noted", "INTEGER")):
            if col not in cols:
                self.conn.execute(f"ALTER TABLE agents ADD COLUMN {col} {kind}")
        for col, kind in (("plan_first", "INTEGER"), ("plan_state", "TEXT"),
                          ("tmux_server", "TEXT"), ("stop_reminded_at", "REAL"),
                          ("reopened_at", "REAL"), ("hooks_off", "TEXT"),
                          ("reviewing_since", "REAL"), ("review_restarted", "REAL"),
                          ("merge_failed", "TEXT"), ("plan_text", "TEXT"), ("config_home", "TEXT"),
                          ("weight", "TEXT"), ("review_slot", "TEXT"), ("failed_why", "TEXT"),
                          ("name", "TEXT")):
            if col not in cols:
                self.conn.execute(f"ALTER TABLE agents ADD COLUMN {col} {kind}")
        if "failed_why" not in cols:
            # Agents failed before the cause was kept: a brief launch_health
            # couldn't deliver is known; the rest stay unknown (service.inbox).
            self.conn.execute("UPDATE agents SET failed_why='delivery' WHERE status='failed' AND id IN "
                              "(SELECT agent_id FROM launch_health WHERE outcome='delivery-failed')")
        if "review_slot" not in review_cols:
            # Preserve supersession metadata while the old reviewer still exists.
            self.conn.execute(
                "UPDATE reviews SET review_slot=(SELECT review_slot FROM agents WHERE id=reviewer_id), "
                "reviewer_created_at=(SELECT created_at FROM agents WHERE id=reviewer_id)"
            )
        task_cols = {r["name"] for r in self.conn.execute("PRAGMA table_info(tasks)")}
        if "plan_first" not in task_cols:
            self.conn.execute("ALTER TABLE tasks ADD COLUMN plan_first INTEGER")
        if "weight" not in task_cols:
            self.conn.execute("ALTER TABLE tasks ADD COLUMN weight TEXT")
        if "offer" not in {r["name"] for r in self.conn.execute("PRAGMA table_info(goal_doc_requests)")}:
            self.conn.execute("ALTER TABLE goal_doc_requests ADD COLUMN offer TEXT")
        if "goal_at" not in {r["name"] for r in self.conn.execute("PRAGMA table_info(goal_doc_requests)")}:
            self.conn.execute("ALTER TABLE goal_doc_requests ADD COLUMN goal_at REAL")
        if "analysis_doc" not in task_cols:
            self.conn.execute("ALTER TABLE tasks ADD COLUMN analysis_doc INTEGER")
        if "waiting" not in task_cols:
            self.conn.execute("ALTER TABLE tasks ADD COLUMN waiting TEXT")
            self.conn.execute("ALTER TABLE tasks ADD COLUMN waiting_since REAL")
        if "pipeline" not in task_cols:
            self.conn.execute("ALTER TABLE tasks ADD COLUMN pipeline TEXT")
        if "forced" not in task_cols:
            self.conn.execute("ALTER TABLE tasks ADD COLUMN forced INTEGER")
        cols = {r["name"] for r in self.conn.execute("PRAGMA table_info(autopilot)")}
        if "checking_since" not in cols:
            self.conn.execute("ALTER TABLE autopilot ADD COLUMN checking_since REAL")
        if "goals_file" not in cols:
            self.conn.execute("ALTER TABLE autopilot ADD COLUMN goals_file TEXT")
        if "usage_resets_at" not in cols:
            self.conn.execute("ALTER TABLE autopilot ADD COLUMN usage_resets_at REAL")
        if "usage_paused_ids" not in cols:
            self.conn.execute("ALTER TABLE autopilot ADD COLUMN usage_paused_ids TEXT")
        if "summary" in cols:
            # Move the development column out of the released table. Another
            # opener may finish the move before this transaction starts.
            with self.tx() as c:
                if "summary" in {r["name"] for r in c.execute("PRAGMA table_info(autopilot)")}:
                    c.execute("INSERT OR IGNORE INTO goal_summaries (root_id, summary) "
                              "SELECT root_id, summary FROM autopilot WHERE summary IS NOT NULL")
                    c.execute("ALTER TABLE autopilot DROP COLUMN summary")
        for col, kind in (("goal_sha", "TEXT"), ("auditor_id", "TEXT"), ("audit_sha", "TEXT"),
                          ("audit_ok", "INTEGER"), ("audit_history", "TEXT"), ("question", "TEXT"),
                          ("nudged_time", "REAL"), ("proposal", "TEXT"), ("external_wait", "TEXT")):
            if col not in cols:
                self.conn.execute(f"ALTER TABLE autopilot ADD COLUMN {col} {kind}")
        cols = {r["name"] for r in self.conn.execute("PRAGMA table_info(milestones)")}
        for col in ("checked_sha", "passed_sha", "profile", "repo"):
            if col not in cols:
                self.conn.execute(f"ALTER TABLE milestones ADD COLUMN {col} TEXT")
        for col in ("state", "state_why"):
            if col not in cols:
                self.conn.execute(f"ALTER TABLE milestones ADD COLUMN {col} TEXT")
        if "ever_passed" not in cols:
            self.conn.execute("ALTER TABLE milestones ADD COLUMN ever_passed INTEGER")
        # Asked first: an UPDATE takes the write lock even when it matches nothing, so every
        # open queued behind every other (a burst of daemon reads, each opening its own DB).
        legacy = "ever_passed IS NULL AND (status='passed' OR passed_sha IS NOT NULL)"
        if self.conn.execute(f"SELECT 1 FROM milestones WHERE {legacy} LIMIT 1").fetchone():
            self.conn.execute(f"UPDATE milestones SET ever_passed=1 WHERE {legacy}")
        # Goals reached before the time was kept: marked now, while they can still be told from later ones.
        unmarked = ("FROM autopilot p WHERE p.state='done' AND NOT EXISTS "
                    "(SELECT 1 FROM agent_marks k WHERE k.agent_id=p.root_id AND k.kind=?)")
        if self.conn.execute(f"SELECT 1 {unmarked} LIMIT 1", (GOAL_REACHED_MARK,)).fetchone():
            self.conn.execute(f"INSERT OR IGNORE INTO agent_marks (agent_id, kind, value) SELECT p.root_id, ?, '0' {unmarked}",
                              (GOAL_REACHED_MARK, GOAL_REACHED_MARK))
        # Rows checked before states were stored: work them out from what was recorded.
        for r in self.conn.execute("SELECT id, status, output, passed_sha FROM milestones "
                                   "WHERE state IS NULL AND status IN ('passed', 'failed')").fetchall():
            state, why = check_state(r["status"] == "passed", r["output"] or "",
                                     r["status"] == "passed" or bool(r["passed_sha"]))
            self.conn.execute("UPDATE milestones SET state=?, state_why=? WHERE id=?", (state, why, r["id"]))
        cols = {r["name"] for r in self.conn.execute("PRAGMA table_info(login_state)")}
        for col in ("interrupted", "account"):
            if col not in cols:
                self.conn.execute(f"ALTER TABLE login_state ADD COLUMN {col} TEXT")
        cache_cols = {r["name"] for r in self.conn.execute("PRAGMA table_info(usage_cache)")}
        if "inode" not in cache_cols:
            self.conn.execute("ALTER TABLE usage_cache ADD COLUMN inode INTEGER")
        mark_cols = {r["name"] for r in self.conn.execute("PRAGMA table_info(history_usage_mark)")}
        if "transcript_path" not in mark_cols:
            self.conn.execute("ALTER TABLE history_usage_mark ADD COLUMN transcript_path TEXT")
        inbox_cols = {r["name"] for r in self.conn.execute("PRAGMA table_info(inbox)")}
        for col, kind in (("held", "INTEGER"), ("noticed_at", "REAL"),
                          ("supervisor_context", "INTEGER")):
            if col not in inbox_cols:
                self.conn.execute(f"ALTER TABLE inbox ADD COLUMN {col} {kind}")
        self._migrate_inbox_startup()
        tables = {r["name"] for r in self.conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if "sidebars" not in tables:
            self.conn.execute(
                """CREATE TABLE sidebars (
                    root_id TEXT PRIMARY KEY REFERENCES agents(id) ON DELETE CASCADE,
                    pane TEXT NOT NULL,
                    updated_at REAL NOT NULL
                )"""
            )
        pool_cols = {r["name"] for r in self.conn.execute("PRAGMA table_info(pool_entries)")}
        for col, kind in (("port_base", "INTEGER"), ("ready", "INTEGER NOT NULL DEFAULT 1")):
            if col not in pool_cols:
                self.conn.execute(f"ALTER TABLE pool_entries ADD COLUMN {col} {kind}")
        routing_cols = {r["name"] for r in self.conn.execute("PRAGMA table_info(routing_decisions)")}
        if "prior" not in routing_cols:
            self.conn.execute("ALTER TABLE routing_decisions ADD COLUMN prior INTEGER NOT NULL DEFAULT 0")
        for col, kind in (("demoted_from", "TEXT"), ("budget_state", "TEXT"), ("seeded_at", "REAL")):
            if col not in routing_cols:
                self.conn.execute(f"ALTER TABLE routing_decisions ADD COLUMN {col} {kind}")
        request_cols = {r["name"] for r in self.conn.execute("PRAGMA table_info(permission_requests)")}
        for col, kind in (("suggestions", "TEXT"), ("channel", "TEXT"), ("answer", "TEXT"),
                          ("hold_until", "REAL")):
            if col not in request_cols:
                self.conn.execute(f"ALTER TABLE permission_requests ADD COLUMN {col} {kind}")
        from brindle.permission_asks import migrate_decisions

        migrate_decisions(self)
        self._move_session_repo_branches()
        self._move_task_wait_noted()
        self._move_agent_roles()
        if "merged_at" not in {r["name"] for r in self.conn.execute("PRAGMA table_info(session_prs)")}:
            self.conn.execute("ALTER TABLE session_prs ADD COLUMN merged_at REAL")
        # Older versions recorded a PR under the reviewer reading it: never its own (session_review.open_pr_for_head).
        reviewers = "WHERE root_id IN (SELECT id FROM agents WHERE mode = 'review')"
        if self.conn.execute(f"SELECT 1 FROM session_prs {reviewers}").fetchone():
            with self.tx() as c:
                c.execute(f"DELETE FROM session_pr_heads {reviewers}")
                c.execute(f"DELETE FROM session_prs {reviewers}")
        health_cols = {r["name"] for r in self.conn.execute("PRAGMA table_info(launch_health)")}
        if "token" not in health_cols:
            self.conn.execute("ALTER TABLE launch_health ADD COLUMN token TEXT NOT NULL DEFAULT ''")
        if "argv_task" not in health_cols:
            self.conn.execute("ALTER TABLE launch_health ADD COLUMN argv_task INTEGER NOT NULL DEFAULT 0")
        if "submitted_prompt" not in health_cols:
            self.conn.execute("ALTER TABLE launch_health ADD COLUMN submitted_prompt TEXT NOT NULL DEFAULT ''")
        if "launched_at" not in health_cols:
            self.conn.execute("ALTER TABLE launch_health ADD COLUMN launched_at REAL")
        if "verifying" not in health_cols:
            self.conn.execute("ALTER TABLE launch_health ADD COLUMN verifying INTEGER NOT NULL DEFAULT 0")
        if "delivery_lead" not in health_cols:
            self.conn.execute("ALTER TABLE launch_health ADD COLUMN delivery_lead TEXT")
        if "origin" not in {r["name"] for r in self.conn.execute("PRAGMA table_info(plans)")}:
            # JSON (plan_ownership.Origin): where a plan this machine built from the Library board came
            # from; NULL for a plan written here.
            self.conn.execute("ALTER TABLE plans ADD COLUMN origin TEXT")
        self._migrate_plan_owners()
        try:   # only brindle.kb needs FTS5: a SQLite built without it still opens
            if not self._has_schema_object("kb_fts"):
                self.conn.execute("CREATE VIRTUAL TABLE IF NOT EXISTS kb_fts USING fts5("
                                  "text, heading_path, chunk_id UNINDEXED)")
        except sqlite3.OperationalError:
            pass
        self._migrate_related_search()

    def _migrate_kept_visual_versions(self) -> None:
        def needs_migration(c):
            columns = c.execute("PRAGMA table_info(kept_visuals)").fetchall()
            return all(r["name"] != "refused_checksum" for r in columns)

        if needs_migration(self.conn):
            with self.tx() as c:
                if needs_migration(c):
                    c.execute("ALTER TABLE kept_visuals ADD COLUMN refused_checksum TEXT")
                    c.execute("ALTER TABLE kept_visual_versions RENAME TO kept_visual_versions_old")
                    c.execute(_KEPT_VISUAL_VERSIONS_SCHEMA)
                    # The old dates were archive times. Keep the deltas and recover plan dates where available.
                    c.execute("INSERT INTO kept_visual_versions (visual_id, rev, at, by, saved, checksum, payload)"
                              " SELECT k.visual_id, k.rev, p.created_at, k.by, k.saved, k.checksum, k.payload"
                              " FROM kept_visual_versions_old k LEFT JOIN plan_revisions p"
                              " ON p.plan_id=k.visual_id AND p.rev=k.rev")
                    c.execute("DROP TABLE kept_visual_versions_old")

    def _migrate_related_search(self) -> None:
        # Document writers replace the chunks and FTS rows in the same transaction
        # as the document row. Track only the fields that can change search results.
        columns = {
            "kb_sources": "id repo_key kind visibility scope",
            "kb_docs": "id source_id external_id title content_hash tombstoned",
            "plans": "id root_id rev markdown owner updated_at",
            "visuals": "id repo_root kind title",
            "agents": "id workspace_id name parent_id mode created_at dismissed_at status",
            "workspaces": "id repo_root name",
            "autopilot": "root_id goal",
            "supervisor_accounts": "agent_id owner",
            "plan_shares": "plan_id owner",
            "session_prs": "root_id branch url",
        }
        definitions = {}
        for table, names in columns.items():
            fields = names.split()
            changed = " OR ".join(
                "((OLD.status='done') IS NOT (NEW.status='done'))" if name == "status"
                else f"OLD.{name} IS NOT NEW.{name}" for name in fields)
            for op, event, guard in (
                ("insert", "INSERT", ""), ("delete", "DELETE", ""),
                ("update", f"UPDATE OF {', '.join(fields)}", f"WHEN {changed}"),
            ):
                name = f"inbox_related_{table}_{op}"
                definitions[name] = (f"CREATE TRIGGER {name} AFTER {event} ON {table} "
                                     f"{guard} BEGIN UPDATE inbox_related_revision SET revision=revision+1; END")
        installed = dict(self.conn.execute(
            "SELECT name, sql FROM sqlite_master WHERE type='trigger' AND name GLOB 'inbox_related_*'"))
        if installed == definitions and self._has_schema_object("inbox_related_revision"):
            return
        with self.tx() as c:
            c.execute("CREATE TABLE IF NOT EXISTS inbox_related_revision (revision INTEGER NOT NULL)")
            c.execute("INSERT INTO inbox_related_revision SELECT 0 "
                      "WHERE NOT EXISTS (SELECT 1 FROM inbox_related_revision)")
            for name, sql in installed.items():
                if definitions.get(name) != sql:
                    quoted = name.replace('"', '""')
                    c.execute(f'DROP TRIGGER "{quoted}"')
            for name, sql in definitions.items():
                if installed.get(name) != sql:
                    c.execute(sql)
            # A migration could have rebuilt a source table and dropped its
            # triggers. A cache from before the repair cannot cover those writes.
            c.execute("UPDATE inbox_related_revision SET revision=revision+1")

    def _migrate_visual_grants(self) -> None:
        def has_scope() -> bool:
            return any(row["name"] == "scope" for row in self.conn.execute("PRAGMA table_info(visual_grants)"))

        if has_scope() and self.conn.execute("SELECT 1 FROM visual_grants LIMIT 1").fetchone() is None:
            return
        with self.tx() as c:
            if not has_scope():
                # Grants from before scopes were tracked are revoked.
                c.execute("ALTER TABLE visual_grants ADD COLUMN scope TEXT NOT NULL DEFAULT 'visual'")
                c.execute("DELETE FROM visual_grants")
            adopt_visual_grants(c)

    def _migrate_plan_grants(self) -> None:
        """A stored plan grant is from an older brindle: this one makes and spends them in one
        transaction. One beside an unapproved plan was that plan's (its draft, or a Redirect) and
        would now allow an unrelated plan; one with no such plan is an ask nobody has written yet."""
        stored = "SELECT root_id FROM visual_scoped_grants WHERE scope='plan'"
        if self.conn.execute(stored + " LIMIT 1").fetchone() is None:
            return
        with self.tx() as c:
            c.execute("INSERT OR IGNORE INTO visual_plan_asks (root_id, asked_at, offer) SELECT root_id, ?, "
                      "root_id IN (SELECT root_id FROM goal_doc_requests WHERE offer='plan:accepted') "
                      "FROM visual_scoped_grants WHERE scope='plan' AND remaining>0 AND root_id NOT IN "
                      "(SELECT root_id FROM plans WHERE state IN ('writing','open','redirected'))", (time.time(),))
            c.execute("DELETE FROM visual_scoped_grants WHERE scope='plan'")

    def _migrate_plan_owners(self) -> None:
        def has_owner(c: sqlite3.Connection) -> bool:
            return any(row["name"] == "owner" for row in c.execute("PRAGMA table_info(plans)"))

        if has_owner(self.conn):
            return
        with self.tx() as c:
            if has_owner(c):
                return
            c.execute("ALTER TABLE plans ADD COLUMN owner TEXT")
            c.execute("UPDATE plans SET owner=COALESCE("
                      " (SELECT owner FROM supervisor_accounts WHERE agent_id=plans.root_id),"
                      " (SELECT owner FROM plan_library_saves WHERE plan_id=plans.id),"
                      " (SELECT owner FROM plan_shares WHERE plan_id=plans.id)) WHERE rev>0")

    def _migrate_inbox_startup(self) -> None:
        if self._has_schema_object("inbox_startup"):
            if "relaunch_notice" not in {r["name"] for r in self.conn.execute("PRAGMA table_info(inbox_startup)")}:
                with self.tx() as c:
                    if "relaunch_notice" not in {r["name"] for r in c.execute("PRAGMA table_info(inbox_startup)")}:
                        c.execute("ALTER TABLE inbox_startup ADD COLUMN relaunch_notice TEXT")
            return
        from brindle.agents import CONFLICT_ROUND_NOTE, FIX_ROUND_NOTE, HEADLESS_CONTINUE, LAST_REVIEW_NOTE
        from brindle.antigravity import WARMUP_END

        with self.tx() as c:
            if self._has_schema_object("inbox_startup"):
                return
            # The table and backfill commit together. Later opens leave new mail alone.
            c.execute("CREATE TABLE inbox_startup ("
                      "message_id INTEGER PRIMARY KEY REFERENCES inbox(id) ON DELETE CASCADE, relaunch_notice TEXT)")
            # Require the worker's own footer as well as its complete task. A follow-up can quote the task.
            fix = HEADLESS_CONTINUE + FIX_ROUND_NOTE
            c.execute("INSERT INTO inbox_startup (message_id) SELECT m.id FROM inbox m JOIN agents a ON a.id=m.agent_id "
                      "WHERE m.sender_id IS NULL AND a.parent_id IS NOT NULL AND ("
                      "(m.delivered_at IS NOT NULL AND (m.body IN (?, ?, ?) OR instr(m.body, ?)=1)) "
                      "OR substr(rtrim(m.body), -length(?))=? OR (length(trim(a.task))>0 "
                      "AND instr(m.body, trim(a.task))>0 "
                      "AND instr(m.body, char(10, 10) || '---' || char(10) || "
                      "'You are running as a brindle worker (agent id ' || a.id || ') on branch ')>0))",
                      (HEADLESS_CONTINUE, HEADLESS_CONTINUE + CONFLICT_ROUND_NOTE, fix,
                       fix + LAST_REVIEW_NOTE, WARMUP_END, WARMUP_END))

    def _has_schema_object(self, name: str) -> bool:
        """Whether table or index ``name`` exists, asked by a read: a CREATE ... IF NOT
        EXISTS takes the write lock even when there is nothing to create, so every
        open would queue behind every other."""
        return self.conn.execute("SELECT 1 FROM sqlite_master WHERE name=?", (name,)).fetchone() is not None

    def _move_session_repo_branches(self) -> None:
        """A development build kept the branch on session_repos itself: copy
        it to session_repo_branches and drop the column. In one transaction,
        rechecked inside it, so a second process opening at the same time
        finds the move done instead of failing on the vanished column."""
        def has_branch(c: sqlite3.Connection) -> bool:
            return "branch" in {r["name"] for r in c.execute("PRAGMA table_info(session_repos)")}

        if not has_branch(self.conn):
            return
        with self.tx() as c:
            if not has_branch(c):
                return
            c.execute("INSERT OR IGNORE INTO session_repo_branches (root_id, alias, branch) "
                      "SELECT root_id, alias, branch FROM session_repos WHERE branch IS NOT NULL")
            c.execute("ALTER TABLE session_repos DROP COLUMN branch")

    def _move_agent_roles(self) -> None:
        """Move the development-only agents.agent column without changing released tables."""
        def has_col(c: sqlite3.Connection) -> bool:
            return "agent" in {r["name"] for r in c.execute("PRAGMA table_info(agents)")}

        if not has_col(self.conn):
            return
        with self.tx() as c:
            if not has_col(c):
                return
            c.execute("INSERT OR IGNORE INTO agent_roles (agent_id, agent) "
                      "SELECT id, agent FROM agents WHERE agent IS NOT NULL")
            c.execute("ALTER TABLE agents DROP COLUMN agent")

    def _move_task_wait_noted(self) -> None:
        """A development build kept the long-wait note on tasks.wait_noted:
        copy it to task_notes and drop the column (same transaction pattern as
        _move_session_repo_branches)."""
        def has_col(c: sqlite3.Connection) -> bool:
            return "wait_noted" in {r["name"] for r in c.execute("PRAGMA table_info(tasks)")}

        if not has_col(self.conn):
            return
        with self.tx() as c:
            if not has_col(c):
                return
            c.execute("INSERT OR IGNORE INTO task_notes (task_id, kind, noted) "
                      "SELECT id, 'wait', wait_noted FROM tasks WHERE wait_noted IS NOT NULL")
            c.execute("ALTER TABLE tasks DROP COLUMN wait_noted")

    @contextmanager
    def tx(self) -> Iterator[sqlite3.Connection]:
        self.conn.execute("BEGIN IMMEDIATE")
        try:
            yield self.conn
            self.conn.execute("COMMIT")
        except BaseException:
            self.conn.execute("ROLLBACK")
            raise

    @contextmanager
    def snapshot(self) -> Iterator[sqlite3.Connection]:
        """Reads that see one moment of the database (a WAL read transaction
        from the first read on), whatever other connections commit meanwhile,
        without holding off their writes. Reads only; inside a transaction
        already, they share that one."""
        if self.conn.in_transaction:
            yield self.conn
            return
        self.conn.execute("BEGIN")
        try:
            yield self.conn
        finally:
            self.conn.execute("COMMIT")

    # -- workspaces --------------------------------------------------------

    def _insert_workspace(self, c: sqlite3.Connection, ws: Workspace) -> None:
        # Folders are kept in one spelling (paths.native), however the caller spelled them.
        c.execute(
            "INSERT INTO workspaces (id, repo_root, name, kind, branch, base_branch, path, port_base,"
            " tmux_session, created_at, session_root) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            (ws.id, paths.native(ws.repo_root), ws.name, ws.kind, ws.branch, ws.base_branch,
             paths.native(ws.path), ws.port_base, ws.tmux_session, ws.created_at, ws.session_root),
        )

    def add_workspace(self, ws: Workspace) -> None:
        with self.tx() as c:
            self._insert_workspace(c, ws)
        bus.publish_ws(self, "workspace.created", ws, workspace_kind=ws.kind, branch=ws.branch)

    def add_pool_claimed_workspace(self, ws: Workspace, claim_token: str) -> None:
        """Register a claimed pool worktree and consume its claim atomically.
        A mismatched or missing claim row rolls back without creating a workspace."""
        with self.tx() as c:
            claim = c.execute(
                "SELECT claim_token, path, repo_root, base_branch FROM pool_claims "
                "WHERE claim_token=?",
                (claim_token,),
            ).fetchone()
            if (claim is None or not paths.same(claim["path"], ws.path)
                    or not paths.same(claim["repo_root"], ws.repo_root)
                    or claim["base_branch"] != ws.base_branch):
                raise ValueError("pool claim does not match the workspace being registered")
            self._insert_workspace(c, ws)
            c.execute("DELETE FROM pool_claims WHERE claim_token=?", (claim_token,))
        bus.publish_ws(self, "workspace.created", ws, workspace_kind=ws.kind, branch=ws.branch)

    def set_workspace_session_root(self, workspace_id: str, session_root: str) -> None:
        """Remember which session owns work in this workspace, even after its worker exits."""
        with self.tx() as c:
            c.execute("UPDATE workspaces SET session_root = ? WHERE id = ?", (session_root, workspace_id))

    def get_workspace(self, ws_id: str) -> Workspace | None:
        row = self.conn.execute("SELECT * FROM workspaces WHERE id=?", (ws_id,)).fetchone()
        return _load(Workspace, row) if row else None

    def claim_review_cap_notice(self, workspace_id: str, *, stalled: bool = False) -> bool:
        """Claim a workspace's cap or stall notice once, across worker replacements.

        Consult persisted state rather than a worker's round count or a
        caller's workspace snapshot; removal clears the claim by cascade.
        """
        table = "review_stall_notices" if stalled else "review_cap_notices"
        with self.tx() as c:
            return c.execute(f"INSERT OR IGNORE INTO {table} (workspace_id) VALUES (?)",
                             (workspace_id,)).rowcount == 1

    def _memory_index_write(self, sql: str, values: tuple) -> bool:
        """An optional write: skipped, not waited for, when the DB is busy."""
        connection = (nullcontext(self.conn) if self.path == ":memory:" else
                      closing(sqlite3.connect(self.path, timeout=_NO_BUSY_WAIT, isolation_level=None)))
        try:
            with connection as c:
                return c.execute(sql, values).rowcount == 1
        except sqlite3.OperationalError as exc:
            if getattr(exc, "sqlite_errorcode", None) == sqlite3.SQLITE_BUSY:
                return False
            raise

    def claim_memory_index_ask(self, path: Path, now: float, last_allowed: float) -> bool:
        """One reminder per index across sessions."""
        return self._memory_index_write(
            "INSERT INTO memory_index_asks (path, asked_at) VALUES (?, ?) "
            "ON CONFLICT(path) DO UPDATE SET asked_at=excluded.asked_at "
            "WHERE memory_index_asks.asked_at <= ?", (paths.key(path), now, last_allowed))

    def memory_index_asked_at(self, path: Path) -> float | None:
        row = self.conn.execute(
            "SELECT asked_at FROM memory_index_asks WHERE path=?",  # spelling-ok: stored and looked up as paths.key
            (paths.key(path),)).fetchone()
        return row["asked_at"] if row else None

    def forget_memory_index_ask(self, path: Path, asked_at: float) -> None:
        """Drop that ask only: another session may have made a newer one since."""
        self._memory_index_write(
            "DELETE FROM memory_index_asks WHERE path=? AND asked_at=?",  # spelling-ok: stored as paths.key
            (paths.key(path), asked_at))

    def find_workspaces(self, repo_root: str | None = None) -> list[Workspace]:
        if repo_root:
            rows = self.conn.execute(
                f"SELECT * FROM workspaces WHERE {_same_path('repo_root')} ORDER BY created_at",
                (_path_arg(repo_root),),
            )
        else:
            rows = self.conn.execute("SELECT * FROM workspaces ORDER BY created_at")
        return [_load(Workspace, r) for r in rows]

    def repo_activity(self) -> dict[str, tuple[float, list[str]]]:
        """Every repo with a workspace: when it was last used (its newest
        workspace or agent) and the session chats there that may still be
        running (interactive agents not paused, done or dismissed: a "failed"
        one's pane may still be up), for the caller to ask their panes. One
        query, for a list that must answer at once."""
        rows = self.conn.execute(
            "SELECT w.repo_root, MAX(MAX(w.created_at), COALESCE(MAX(a.created_at), 0)),"
            " GROUP_CONCAT(CASE WHEN a.mode='interactive' AND a.status NOT IN ('paused','done')"
            "          AND a.dismissed_at IS NULL THEN a.id END)"
            " FROM workspaces w LEFT JOIN agents a ON a.workspace_id = w.id GROUP BY w.repo_root")
        return {root: (float(used or 0), chats.split(",") if chats else []) for root, used, chats in rows}

    def workspace_by_path(self, path: str) -> Workspace | None:
        """The workspace at ``path``, however it is spelled: on Windows a row
        written with the other slashes or drive-letter case still matches
        (``paths.key``)."""
        row = self.conn.execute(f"SELECT * FROM workspaces WHERE {_same_path('path')} ORDER BY created_at",
                                (_path_arg(path),)).fetchone()
        return _load(Workspace, row) if row else None

    def workspaces_sharing(self, repo_root: str, *, path: str | None = None,
                           branch: str | None = None,
                           exclude_id: str | None = None) -> list[Workspace]:
        """Registered worktree workspaces of ``repo_root`` on ``path`` or on
        ``branch`` (either matches), other than ``exclude_id``."""
        rows = self.conn.execute(
            f"SELECT * FROM workspaces WHERE {_same_path('repo_root')} AND kind='worktree' ORDER BY created_at",
            (_path_arg(repo_root),),
        )
        found = [_load(Workspace, r) for r in rows]
        return [w for w in found if w.id != exclude_id
                and (paths.same(w.path, path)
                     or (branch is not None and w.branch == branch))]

    def workspace_by_tmux_session(self, session: str) -> Workspace | None:
        row = self.conn.execute(
            "SELECT * FROM workspaces WHERE tmux_session=?", (session,)
        ).fetchone()
        return _load(Workspace, row) if row else None

    @staticmethod
    def _close_root_plans(c: sqlite3.Connection, root_id: str, tip: str | None) -> None:
        """Close locally before removing the root so sync never sees an orphaned open plan."""
        c.execute("INSERT OR REPLACE INTO retained_plan_refs (plan_id, branch, base_branch, tip) "
                  "SELECT p.id, w.branch, w.base_branch, ? FROM plans p JOIN agents a ON a.id=p.root_id "
                  "JOIN workspaces w ON w.id=a.workspace_id WHERE p.root_id=?", (tip, root_id))
        c.execute("UPDATE plans SET state='closed', updated_at=? WHERE root_id=?"
                  " AND state IN ('open','redirected','writing')", (time.time(), root_id))

    def _plan_tip(self, column: str, value: str) -> str | None:
        """The commit the branch of a workspace whose session has plans is at, asked before the
        transaction that removes the session: ``column`` names the agent or its workspace."""
        row = self.conn.execute("SELECT w.repo_root, w.branch FROM plans p JOIN agents a ON a.id=p.root_id"
                                f" JOIN workspaces w ON w.id=a.workspace_id WHERE a.{column}=? LIMIT 1", (value,)).fetchone()
        if row is None:
            return None
        from brindle import disk, git

        try:
            return disk.kept_tip(row["repo_root"], row["branch"])
        except (git.GitError, OSError):     # the repository is gone
            return None

    def delete_workspace(self, ws_id: str, *, expected_agents: set[str] | None = None) -> bool:
        """Delete a workspace unless an agent joined after the caller chose it."""
        tip = self._plan_tip("workspace_id", ws_id)
        kept = self._goal_archive_extras(self._GOALS_IN_WORKSPACE, (ws_id,))
        with self._goal_archive_tx(kept) as c:
            ws = self.get_workspace(ws_id)
            members = c.execute("SELECT id, parent_id FROM agents WHERE workspace_id=?", (ws_id,)).fetchall()
            if expected_agents is not None and any(a["id"] not in expected_agents for a in members):
                return False
            # Capture the roots under the same write lock as the cascade. Their
            # written plans survive, but no longer have a session to act on them.
            roots = [a["id"] for a in members if a["parent_id"] is None]
            for root_id in roots:
                self._close_root_plans(c, root_id, tip)
            for a in members:
                self.cancel_unstarted_tasks(a["id"])
            self._archive_goals(kept)   # before the cascade (workspace -> agents -> autopilot) takes them
            c.execute("DELETE FROM workspaces WHERE id=?", (ws_id,))
        if ws:
            if roots:
                from brindle import visuals

                visuals.forget_sessions(self, ws.repo_root, roots, keep_plans=True)
            bus.publish_ws(self, "workspace.removed", ws, branch=ws.branch)
        return True

    # -- attached repos (brindle.repos) ---------------------------------------

    def add_session_repo(self, root_id: str, alias: str, repo_root: str, branch: str | None = None) -> None:
        # In the spelling workspaces keep (paths.native): the attached checkout is found by joining the two.
        with self.tx() as c:
            c.execute("INSERT INTO session_repos (root_id, alias, repo_root, added_at) VALUES (?,?,?,?)",
                      (root_id, alias, paths.native(repo_root), time.time()))
            if branch is not None:
                c.execute("INSERT INTO session_repo_branches (root_id, alias, branch) VALUES (?,?,?)",
                          (root_id, alias, branch))

    def remove_session_repo(self, root_id: str, alias: str) -> bool:
        with self.tx() as c:
            cur = c.execute("DELETE FROM session_repos WHERE root_id=? AND alias=?", (root_id, alias))
            return cur.rowcount > 0

    def session_repos(self, root_id: str | None = None) -> list[SessionRepo]:
        """A session's attached repos in the order they were added; every
        session's when ``root_id`` is None."""
        sql = ("SELECT r.root_id, r.alias, r.repo_root, r.added_at, b.branch FROM session_repos r "
               "LEFT JOIN session_repo_branches b ON b.root_id=r.root_id AND b.alias=r.alias")
        if root_id:
            rows = self.conn.execute(sql + " WHERE r.root_id=? ORDER BY r.added_at", (root_id,))
        else:
            rows = self.conn.execute(sql + " ORDER BY r.added_at")
        return [_load(SessionRepo, r) for r in rows]

    def used_port_bases(self) -> set[int]:
        rows = self.conn.execute(
            "SELECT port_base FROM workspaces WHERE port_base IS NOT NULL "
            "UNION SELECT port_base FROM pool_entries WHERE port_base IS NOT NULL"
        )
        return {r[0] for r in rows}

    # -- worktree pool -------------------------------------------------------

    def add_pool_entry(self, e: PoolEntry) -> None:
        with self.tx() as c:
            c.execute(
                "INSERT INTO pool_entries (path, repo_root, base_branch, base_sha, branch, "
                "fingerprint, port_base, ready, created_at) VALUES (?,?,?,?,?,?,?,?,?)",
                (paths.native(e.path), paths.native(e.repo_root), e.base_branch, e.base_sha, e.branch,
                 e.fingerprint, e.port_base, e.ready, e.created_at),
            )

    def mark_pool_ready(self, path: str) -> None:
        with self.tx() as c:
            c.execute(f"UPDATE pool_entries SET ready=1 WHERE {_same_path('path')}", (_path_arg(path),))

    def pool_entries(
        self, repo_root: str, base_branch: str | None = None, ready_only: bool = True
    ) -> list[PoolEntry]:
        clauses, params = [_same_path("repo_root")], [_path_arg(repo_root)]
        if base_branch:
            clauses.append("base_branch=?")
            params.append(base_branch)
        if ready_only:
            clauses.append("ready=1")
        rows = self.conn.execute(
            f"SELECT * FROM pool_entries WHERE {' AND '.join(clauses)} ORDER BY created_at",
            params,
        )
        return [_load(PoolEntry, r) for r in rows]

    def count_pool_entries(self, repo_root: str, base_branch: str) -> int:
        row = self.conn.execute(
            f"SELECT COUNT(*) FROM pool_entries WHERE {_same_path('repo_root')} AND base_branch=? AND ready=1",
            (_path_arg(repo_root), base_branch),
        ).fetchone()
        return int(row[0])

    def take_pool_entry(self, repo_root: str, base_branch: str) -> PoolEntry | None:
        """Atomically claim (remove and return) the oldest matching ready
        entry, if any, so two concurrent creates never claim the same one."""
        with self.tx() as c:
            row = c.execute(
                f"SELECT * FROM pool_entries WHERE {_same_path('repo_root')} AND base_branch=? AND ready=1 "
                "ORDER BY created_at LIMIT 1",
                (_path_arg(repo_root), base_branch),
            ).fetchone()
            if not row:
                return None
            token = uuid.uuid4().hex
            c.execute("DELETE FROM pool_entries WHERE path=?", (row["path"],))  # spelling-ok: the row's own value
            c.execute(
                "INSERT INTO pool_claims "
                "(path, claim_token, repo_root, base_branch, base_sha, branch, "
                "fingerprint, port_base, target_branch, state, claimed_at) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                (row["path"], token, row["repo_root"], row["base_branch"], row["base_sha"],
                 row["branch"], row["fingerprint"], row["port_base"], None, "active", time.time()),
            )
            entry = _load(PoolEntry, row)
            entry.claim_token = token
            return entry

    def reserve_pool_entry_cleanup(self, repo_root: str, path: str) -> PoolClaim | None:
        """Atomically move a pool entry into a durable cleanup reservation."""
        with self.tx() as c:
            row = c.execute(
                f"SELECT * FROM pool_entries WHERE {_same_path('repo_root')} AND {_same_path('path')}",
                (_path_arg(repo_root), _path_arg(path)),
            ).fetchone()
            if row is None:
                return None
            if c.execute(
                f"SELECT 1 FROM pool_claims WHERE {_same_path('path')} UNION ALL "
                f"SELECT 1 FROM workspaces WHERE {_same_path('path')} LIMIT 1",
                (_path_arg(path), _path_arg(path)),
            ).fetchone():
                return None
            # The row found, as it is stored.
            deleted = c.execute("DELETE FROM pool_entries WHERE path=?", (row["path"],))  # spelling-ok: as stored
            if deleted.rowcount != 1:
                return None

            claim_token = uuid.uuid4().hex
            claimed_at = time.time()
            inserted = c.execute(
                "INSERT INTO pool_claims "
                "(path, claim_token, repo_root, base_branch, base_sha, branch, "
                "fingerprint, port_base, target_branch, state, claimed_at) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                (
                    row["path"], claim_token, row["repo_root"], row["base_branch"],
                    row["base_sha"], row["branch"], row["fingerprint"], row["port_base"],
                    None, "cleanup_pending", claimed_at,
                ),
            )
            if inserted.rowcount != 1:
                raise RuntimeError("could not insert pool cleanup reservation")
            return PoolClaim(
                path=row["path"],
                claim_token=claim_token,
                repo_root=row["repo_root"],
                base_branch=row["base_branch"],
                base_sha=row["base_sha"],
                branch=row["branch"],
                fingerprint=row["fingerprint"],
                port_base=row["port_base"],
                state="cleanup_pending",
                claimed_at=claimed_at,
            )

    def reserve_abandoned_pool_claim_cleanup(self, claim_token: str) -> bool:
        """Move an active, unregistered claim into durable cleanup ownership."""
        with self.tx() as c:
            updated = c.execute(
                "UPDATE pool_claims SET state='cleanup_pending' "
                "WHERE claim_token=? AND state='active' "
                "AND NOT EXISTS (SELECT 1 FROM workspaces WHERE "
                + ("path_key(workspaces.path)=path_key(pool_claims.path))" if paths.windows()
                   else "workspaces.path=pool_claims.path)"),
                (claim_token,),
            )
            return updated.rowcount == 1

    def mark_pool_cleanup_remove_pending(self, claim_token: str) -> bool:
        """Record that teardown finished and only worktree removal remains."""
        with self.tx() as c:
            updated = c.execute(
                "UPDATE pool_claims SET state='remove_pending' "
                "WHERE claim_token=? AND state='cleanup_pending'",
                (claim_token,),
            )
            return updated.rowcount == 1

    def pool_cleanup_reservation(self, repo_root: str, path: str) -> PoolClaim | None:
        row = self.conn.execute(
            f"SELECT * FROM pool_claims WHERE {_same_path('repo_root')} AND {_same_path('path')} "
            "AND state IN ('cleanup_pending', 'remove_pending')",
            (_path_arg(repo_root), _path_arg(path)),
        ).fetchone()
        return _load(PoolClaim, row) if row else None

    def delete_pool_cleanup_reservation(self, claim_token: str, expected_state: str) -> bool:
        """Delete a cleanup reservation only if its token and state still match."""
        if expected_state not in ("cleanup_pending", "remove_pending"):
            return False
        with self.tx() as c:
            deleted = c.execute(
                "DELETE FROM pool_claims WHERE claim_token=? AND state=?",
                (claim_token, expected_state),
            )
            return deleted.rowcount == 1

    def pool_claims(self, repo_root: str | None = None) -> list[PoolClaim]:
        if repo_root:
            rows = self.conn.execute(
                f"SELECT * FROM pool_claims WHERE {_same_path('repo_root')} ORDER BY claimed_at",
                (_path_arg(repo_root),),
            ).fetchall()
        else:
            rows = self.conn.execute(
                "SELECT * FROM pool_claims ORDER BY claimed_at",
            ).fetchall()
        return [_load(PoolClaim, row) for row in rows]

    def mark_pool_claim_cleanup_pending(self, claim_token: str) -> None:
        with self.tx() as c:
            c.execute(
                "UPDATE pool_claims SET state='cleanup_pending' WHERE claim_token=?",
                (claim_token,),
            )

    def mark_pool_claim_target(self, claim_token: str, target_branch: str) -> None:
        with self.tx() as c:
            c.execute(
                "UPDATE pool_claims SET target_branch=? WHERE claim_token=?",
                (target_branch, claim_token),
            )

    def delete_pool_claim(self, claim_token: str) -> int:
        with self.tx() as c:
            return c.execute(
                "DELETE FROM pool_claims WHERE claim_token=?",
                (claim_token,),
            ).rowcount

    def delete_pool_entry(self, path: str) -> int:
        """Returns the number of rows deleted (0 or 1). A caller trimming or
        sweeping the pool must check this: a concurrent claim (take_pool_entry)
        may have already removed the row, in which case the worktree now
        belongs to a workspace and must not be discarded."""
        with self.tx() as c:
            cur = c.execute(f"DELETE FROM pool_entries WHERE {_same_path('path')}", (_path_arg(path),))
            return cur.rowcount

    def record_pool_failure(self, repo_root: str, base_branch: str) -> None:
        with self.tx() as c:
            c.execute(
                "INSERT INTO pool_failures (repo_root, base_branch, failed_at) VALUES (?,?,?) "
                "ON CONFLICT(repo_root, base_branch) DO UPDATE SET failed_at=excluded.failed_at",
                (paths.native(repo_root), base_branch, time.time()),
            )

    def last_pool_failure(self, repo_root: str, base_branch: str) -> float | None:
        # MAX: an older row may be kept in another spelling of the folder.
        row = self.conn.execute(
            f"SELECT MAX(failed_at) FROM pool_failures WHERE {_same_path('repo_root')} AND base_branch=?",
            (_path_arg(repo_root), base_branch),
        ).fetchone()
        return float(row[0]) if row and row[0] is not None else None

    def clear_pool_failure(self, repo_root: str, base_branch: str) -> None:
        with self.tx() as c:
            c.execute(
                f"DELETE FROM pool_failures WHERE {_same_path('repo_root')} AND base_branch=?",
                (_path_arg(repo_root), base_branch),
            )

    # -- session credentials -----------------------------------------------

    def set_session_credential(self, session_id: str, key: str, value: str, updated_at: float | None = None) -> None:
        self._enforce_permissions()
        ts = time.time() if updated_at is None else float(updated_at)
        with self.tx() as c:
            c.execute(
                "INSERT INTO session_credentials (session_id, key, value, updated_at) "
                "VALUES (?, ?, ?, ?) ON CONFLICT(session_id, key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at",
                (session_id, key, value, ts),
            )
        self._enforce_permissions()

    def session_routing_goal(self, root_id: str) -> dict | None:
        """The weights session ``root_id`` aims routing for, or None (not set there)."""
        row = self.conn.execute("SELECT weights FROM session_routing_goals WHERE root_id=?",
                                (root_id,)).fetchone()
        if row is None:
            return None
        try:
            got = json.loads(row["weights"])
        except ValueError:
            return None
        return got if isinstance(got, dict) else None

    def set_session_routing_goal(self, root_id: str, weights: dict | None) -> None:
        """Set (None: clear) session ``root_id``'s routing goal."""
        with self.tx() as c:
            if weights is None:
                c.execute("DELETE FROM session_routing_goals WHERE root_id=?", (root_id,))
            else:
                c.execute("INSERT INTO session_routing_goals (root_id, weights, updated_at) VALUES (?, ?, ?) "
                          "ON CONFLICT(root_id) DO UPDATE SET weights=excluded.weights, "
                          "updated_at=excluded.updated_at", (root_id, json.dumps(weights), time.time()))

    def session_token_saving(self, root_id: str, *, now: float | None = None) -> bool:
        """Whether new assignments should save tokens for this session. Off lasts
        until every limit it covers has reset."""
        now = time.time() if now is None else now
        reset, = self.conn.execute(
            "SELECT MAX(resets_at) FROM session_token_saving_overrides WHERE root_id=?", (root_id,),
        ).fetchone()
        return reset is None or reset <= now

    def set_session_token_saving(self, root_id: str, cycles: Iterable[tuple[str, str, float]] = ()) -> None:
        """Record the provider, scope and reset of each window at its limit. Empty enables saving."""
        now = time.time()
        cycles = tuple(cycles)
        with self.tx() as c:
            if cycles and not self.session_token_saving(root_id, now=now):
                return  # A repeated off action leaves the original cycles bound to the choice.
            c.execute("DELETE FROM session_token_saving_overrides WHERE root_id=?", (root_id,))
            if cycles and all(math.isfinite(reset) and reset > now for _, _, reset in cycles):
                c.executemany(
                    "INSERT OR IGNORE INTO session_token_saving_overrides (root_id, provider, scope, resets_at) "
                    "SELECT id, ?, ?, ? FROM agents WHERE id=? AND parent_id IS NULL "
                    "AND mode='interactive' AND status!='done' AND dismissed_at IS NULL",
                    ((provider, scope, reset, root_id) for provider, scope, reset in cycles),
                )

    def manual_token_saving(self) -> bool:
        """Whether the person switched token saving on by hand: one switch for
        every session and repo, on until switched off. Kept with their settings."""
        return user_settings().get("manual_token_saving") is True

    def set_manual_token_saving(self, on: bool) -> None:
        set_user("manual_token_saving", on)

    def get_session_credentials(self, session_id: str) -> dict[str, str]:
        rows = self.conn.execute(
            "SELECT key, value FROM session_credentials WHERE session_id=?",
            (session_id,),
        ).fetchall()
        return {k: v for k, v in rows}

    def get_session_credentials_with_timestamps(self, session_id: str) -> dict[str, tuple[str, float]]:
        rows = self.conn.execute(
            "SELECT key, value, updated_at FROM session_credentials WHERE session_id=?",
            (session_id,),
        ).fetchall()
        return {k: (v, float(ts or 0.0)) for k, v, ts in rows}

    def clear_session_credentials(self, session_id: str) -> None:
        with self.tx() as c:
            c.execute("DELETE FROM session_credentials WHERE session_id=?", (session_id,))


    # -- agents ------------------------------------------------------------

    def record_agent_launch_model(self, agent_id: str, model: str | None) -> None:
        with self.tx() as c:
            if model is not None:
                c.execute("INSERT OR REPLACE INTO agent_launch_models (agent_id, model) VALUES (?,?)",
                          (agent_id, model))
            else:
                c.execute("DELETE FROM agent_launch_models WHERE agent_id=?", (agent_id,))

    def agent_launch_model(self, agent_id: str) -> str | None:
        row = self.conn.execute("SELECT model FROM agent_launch_models WHERE agent_id=?", (agent_id,)).fetchone()
        return row["model"] if row else None

    def set_agent_milestone(self, agent_id: str, title: str) -> None:
        with self.tx() as c:
            c.execute("INSERT OR REPLACE INTO agent_milestones (agent_id, title) VALUES (?,?)", (agent_id, title))

    def set_task_milestone(self, task_id: str, title: str) -> None:
        with self.tx() as c:
            c.execute("INSERT OR REPLACE INTO task_milestones (task_id, title) VALUES (?,?)", (task_id, title))

    def task_milestone(self, task_id: str) -> str | None:
        row = self.conn.execute("SELECT title FROM task_milestones WHERE task_id=?", (task_id,)).fetchone()
        return row["title"] if row else None

    def agent_milestone(self, agent_id: str) -> str | None:
        row = self.conn.execute("SELECT title FROM agent_milestones WHERE agent_id=?", (agent_id,)).fetchone()
        return row["title"] if row else None

    def add_agent(self, a: Agent, *, task_id: str | None = None,
                  on_insert: Callable[[Agent], None] | None = None) -> None:
        from brindle import active_ping

        if a.tmux_server is None:
            # An agent's window goes on the tmux server brindle is using when
            # its row is made (agents._open_window re-records it on launch,
            # for a resume on another server). Only rows an older brindle
            # made have no server, and count as the default server's.
            from brindle import tmux

            a.tmux_server = tmux.current_server()
        with self.tx() as c:
            c.execute(
                "INSERT INTO agents (id, workspace_id, profile, provider, parent_id, mode, "
                "status, tmux_window, result, created_at, status_since, task, session_ref, "
                "headless, transcript_path, done_when, inbox_socket, inbox_token, review_sha, "
                "tmux_server, config_home) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (a.id, a.workspace_id, a.profile, a.provider, a.parent_id, a.mode,
                 a.status, a.tmux_window, a.result, a.created_at,
                 a.status_since or a.created_at, a.task, a.session_ref, a.headless,
                 a.transcript_path, a.done_when, a.inbox_socket, a.inbox_token, a.review_sha,
                 a.tmux_server, a.config_home),
            )
            if task_id is not None:
                if not self.task_owner_open(a.parent_id):
                    raise ValueError("Task's session is closed or gone")
                linked = c.execute(
                    "INSERT INTO task_launches (task_id, agent_id) "
                    "SELECT id, ? FROM tasks WHERE id=? AND caller_id IS ? AND state='starting' AND agent_id IS NULL "
                    "AND id NOT IN (SELECT task_id FROM task_interruptions)",
                    (a.id, task_id, a.parent_id),
                )
                if not linked.rowcount:
                    raise ValueError("Task is no longer starting")
            if a.agent is not None:
                c.execute("INSERT INTO agent_roles (agent_id, agent) VALUES (?,?)", (a.id, a.agent))
            active_ping.mark_app_session(c, a)
            if on_insert is not None:
                on_insert(a)

    def data_version(self) -> int:
        """Changes whenever another connection commits to the database: a
        constant-time way to ask "did anything change since I last looked"."""
        return self.conn.execute("PRAGMA data_version").fetchone()[0]

    def get_agent(self, agent_id: str) -> Agent | None:
        row = self.conn.execute("SELECT a.*, r.agent FROM agents a "
                                "LEFT JOIN agent_roles r ON r.agent_id=a.id WHERE a.id=?",
                                (agent_id,)).fetchone()
        return _load(Agent, row) if row else None

    def get_agents(self, agent_ids) -> dict[str, Agent]:
        """The agents of ``agent_ids`` that exist, by id: one query per 500 ids, not one per agent."""
        ids, found = list(dict.fromkeys(agent_ids)), {}
        for at in range(0, len(ids), 500):
            chunk = ids[at:at + 500]
            rows = self.conn.execute("SELECT a.*, r.agent FROM agents a LEFT JOIN agent_roles r ON r.agent_id=a.id "
                                     f"WHERE a.id IN ({','.join('?' * len(chunk))})", chunk)
            found.update((row["id"], _load(Agent, row)) for row in rows)
        return found

    def list_agents(self, workspace_id: str | None = None) -> list[Agent]:
        if workspace_id:
            rows = self.conn.execute(
                "SELECT a.*, r.agent FROM agents a LEFT JOIN agent_roles r ON r.agent_id=a.id "
                "WHERE a.workspace_id=? ORDER BY a.created_at", (workspace_id,)
            )
        else:
            rows = self.conn.execute("SELECT a.*, r.agent FROM agents a "
                                     "LEFT JOIN agent_roles r ON r.agent_id=a.id ORDER BY a.rowid")
            # Sorted here: SQLite's sorter copies every wide row, most of this read's cost.
            return sorted(_load_all(Agent, rows), key=lambda a: a.created_at)
        return _load_all(Agent, rows)

    def list_live_agents(self) -> list[Agent]:
        """``list_agents`` without the finished ones ("done"). For anything that
        polls: a database keeps every agent it ever ran, nearly all of them done."""
        return _load_all(Agent, self.conn.execute(
            "SELECT a.*, r.agent FROM agents a LEFT JOIN agent_roles r ON r.agent_id=a.id "
            "WHERE a.status != 'done' ORDER BY a.created_at"))

    def pane_claims(self, server: str | None, pane_ids: set[str] | None) -> dict[str, str]:
        """Most recent recorded claim, a finished agent's too, on each requested
        pane (None: every one) of this tmux server."""
        if pane_ids is None:
            return {row["tmux_window"]: row["id"] for row in self.conn.execute(
                "SELECT tmux_window, id FROM agents WHERE NULLIF(tmux_server, '') IS ? "
                "AND tmux_window != '' ORDER BY created_at, rowid", (server,))}
        ids, claims = list(pane_ids), {}
        for at in range(0, len(ids), 500):
            chunk = ids[at:at + 500]
            rows = self.conn.execute(
                "SELECT tmux_window, id FROM agents WHERE NULLIF(tmux_server, '') IS ? "
                f"AND tmux_window IN ({','.join('?' * len(chunk))}) ORDER BY created_at",
                (server, *chunk),
            )
            claims.update((row["tmux_window"], row["id"]) for row in rows)
        return claims

    def children(self, parent_id: str) -> list[Agent]:
        rows = self.conn.execute(
            "SELECT a.*, r.agent FROM agents a LEFT JOIN agent_roles r ON r.agent_id=a.id "
            "WHERE a.parent_id=? ORDER BY a.created_at", (parent_id,)
        )
        return [_load(Agent, r) for r in rows]

    def update_agent(self, agent_id: str, *, merge_notice: str | None = None, **fields: object) -> None:
        if "status" in fields:
            status = fields.pop("status")
            self.set_status(agent_id, str(status))
            if not fields:
                return
        has_agent = "agent" in fields
        agent = fields.pop("agent", None)
        cols = ", ".join(f"{k}=?" for k in fields)
        with self.tx() as c:
            if has_agent:
                if agent is None:
                    c.execute("DELETE FROM agent_roles WHERE agent_id=?", (agent_id,))
                else:
                    c.execute("INSERT INTO agent_roles (agent_id, agent) "
                              "SELECT id, ? FROM agents WHERE id=? "
                              "ON CONFLICT(agent_id) DO UPDATE SET agent=excluded.agent", (agent, agent_id))
            if fields:
                c.execute(f"UPDATE agents SET {cols} WHERE id=?", (*fields.values(), agent_id))
            if "merge_failed" in fields:
                self.set_mark_tx(c, agent_id, MERGE_NOTICE, merge_notice)
            if fields.get("tmux_window"):
                # The first pane of a supervisor a quota switch launched is that launch's. Should the
                # switch fail, only that one is brindle's to stop: a resume opens another.
                c.execute(f"UPDATE provider_switches SET pause_pending=(SELECT {self.PANE} FROM agents a WHERE a.id=?) "
                          "WHERE new_root_id=? AND state='switching' AND pause_pending IS NULL", (agent_id, agent_id))
        if "pipeline" in fields:   # the review / merge pipeline's step for this worker
            bus.publish_agent(self, "agent.pipeline", agent_id, pipeline=fields["pipeline"],
                              merge_failed=bool(fields.get("merge_failed")))

    def claim_note(self, agent_id: str, since: float, near: float = 0.0) -> tuple[bool, float | None]:
        """Atomically set stuck_noted to ``since`` unless it already is (or,
        with ``near``, is within that many seconds of it). Every
        brindle process sweeps (the daemon, each session's MCP server), so only
        the one that wins may send that note. Returns whether it won, and
        the value it replaced (for ``release_note``)."""
        with self.tx() as c:
            row = c.execute("SELECT stuck_noted FROM agents WHERE id=?", (agent_id,)).fetchone()
            cur = c.execute("UPDATE agents SET stuck_noted=? WHERE id=? AND stuck_noted IS NOT ?"
                            " AND (stuck_noted IS NULL OR ABS(stuck_noted - ?) >= ?)",
                            (since, agent_id, since, since, near))
        return cur.rowcount == 1, row["stuck_noted"] if row else None

    def claim_unreported(self, agent_id: str, since: float, previous: float | None,
                         *, reopened_at: float | None, status_since: float | None) -> bool:
        """Claim the stop read by the caller, without replacing a newer alert.

        Reviewer recovery clears the alert so a later stop can be handled.
        Its reopened_at changes in that same write: checking it prevents an
        old snapshot from reclaiming the cleared alert and escalating the
        reviewer just resumed. status_since also rejects a different turn.
        """
        with self.tx() as c:
            cur = c.execute("UPDATE agents SET unreported_noted=? WHERE id=? AND unreported_noted IS ?"
                            " AND reopened_at IS ? AND COALESCE(status_since, created_at) IS ?",
                            (since, agent_id, previous, reopened_at, status_since))
        return cur.rowcount == 1

    def _outbox_follow(self, c, row):
        """``row``, or the row it was folded into (canonical_id), however far."""
        while row is not None and row["state"] == "superseded" and row["canonical_id"]:
            row = c.execute("SELECT * FROM report_outbox WHERE id=?", (row["canonical_id"],)).fetchone()
        return row

    def outbox_get(self, row_id: int):
        """The row ``row_id`` now stands for (see ``_outbox_follow``)."""
        row = self.conn.execute("SELECT * FROM report_outbox WHERE id=?", (row_id,)).fetchone()
        return self._outbox_follow(self.conn, row)

    def outbox_receive(self, agent_id: str, digest: str, payload: str):
        """Record a received report, in one transaction, before anything slow
        (the branch head is bound later: ``outbox_bind``), or find the unbound
        row an earlier call of the same summary left. ``is_first``: the agent
        had no result yet."""
        now = time.time()
        with self.tx() as c:
            row = c.execute("SELECT * FROM report_outbox WHERE agent_id=? AND digest=? AND head IS NULL"
                            " AND state IN ('received','rejected','accepted')", (agent_id, digest)).fetchone()
            if row is None:
                had = c.execute("SELECT result FROM agents WHERE id=?", (agent_id,)).fetchone()
                cur = c.execute("INSERT INTO report_outbox (agent_id, head, digest, payload, is_first,"
                                " state, created_at, updated_at) VALUES (?,NULL,?,?,?,'received',?,?)",
                                (agent_id, digest, payload, int(had is None or had["result"] is None), now, now))
                row = c.execute("SELECT * FROM report_outbox WHERE id=?", (cur.lastrowid,)).fetchone()
            return row

    def outbox_bind(self, row_id: int, head: str):
        """Bind ``head`` to a received report. If the same summary was already
        reported at that head, this row is folded into that one (superseded,
        canonical_id set; never deleted) and that one is returned. A row some
        other call already bound or folded gives the row it stands for."""
        with self.tx() as c:
            row = c.execute("SELECT * FROM report_outbox WHERE id=?", (row_id,)).fetchone()
            if row["head"] is not None or row["state"] == "superseded":
                return self._outbox_follow(c, row)
            same = c.execute("SELECT * FROM report_outbox WHERE agent_id=? AND digest=? AND head=?",
                             (row["agent_id"], row["digest"], head)).fetchone()
            if same is not None:
                c.execute("UPDATE report_outbox SET state='superseded', canonical_id=?, updated_at=?"
                          " WHERE id=? AND head IS NULL AND state IN ('received','rejected','accepted')",
                          (same["id"], time.time(), row_id))
                return self._outbox_follow(c, same)
            c.execute("UPDATE report_outbox SET head=? WHERE id=? AND head IS NULL", (head, row_id))
            return c.execute("SELECT * FROM report_outbox WHERE id=?", (row_id,)).fetchone()

    def outbox_reject(self, row_id: int) -> bool:
        """A report that failed validation: received -> rejected. False if another
        call moved it on (the caller reloads and follows the row's state)."""
        with self.tx() as c:
            return c.execute("UPDATE report_outbox SET state='rejected', updated_at=? WHERE id=?"
                             " AND state IN ('received','rejected')", (time.time(), row_id)).rowcount == 1

    def outbox_accept(self, row_id: int, agent_id: str, payload: str) -> bool:
        """received/rejected -> accepted, and promote the report into the agent's
        result, in one transaction. Only the call that wins the transition
        writes ``agents.result``; the others get False."""
        with self.tx() as c:
            won = c.execute("UPDATE report_outbox SET state='accepted', updated_at=? WHERE id=?"
                            " AND state IN ('received','rejected')", (time.time(), row_id)).rowcount == 1
            if won:
                c.execute("UPDATE agents SET result=? WHERE id=?", (mask(payload), agent_id))
        if won:
            self._publish_result(agent_id)
        return won

    def _publish_result(self, agent_id: str) -> None:
        """The "agent.result" event, carrying what readers need once the
        agent's row may be gone (brindle.supervisor_state): its mode, profile,
        branch and (the start of its masked) result."""
        try:
            row = self.conn.execute(
                "SELECT a.mode, a.profile, a.result, w.branch FROM agents a"
                " LEFT JOIN workspaces w ON w.id = a.workspace_id WHERE a.id=?", (agent_id,)).fetchone()
        except sqlite3.Error:
            row = None
        fields = ({"mode": row["mode"], "profile": row["profile"], "branch": row["branch"],
                   "result": (row["result"] or "")[:RESULT_EVENT_CHARS]} if row else {})
        bus.publish_agent(self, "agent.result", agent_id, **fields)

    def outbox_deliver(self, row_id: int, *, message: tuple | None = None,
                       agent_fields: dict | None = None, nothing: bool = False) -> bool:
        """THE delivery of a report: accepted -> delivered, in ONE transaction
        with what delivers it, which must be stored: ``message`` (supervisor id,
        body, sender, held, line -> its inbox row, or with ``line`` (body -> one
        line) the full text kept as read plus the one line queued), and/or
        ``agent_fields`` (the pipeline's claim on the worker, e.g. a review),
        or ``nothing`` when there is no one to tell (the caller says so). It also
        supersedes the agent's older undelivered reports. False, writing nothing,
        unless this call won accepted -> delivered: only that call does the
        outside work (a notice, a reviewer)."""
        if message is None and not agent_fields and not nothing:
            raise ValueError("a delivery needs a message, a claim, or nothing to tell")
        from contextlib import nullcontext
        from brindle import agents, identity_lock

        # Preparation can outlive a sign-in change or a competing delivery.
        # Authorize the current recipient under the same lock as notification,
        # inside the transaction, immediately before writing any message.
        with agents.delivery_lock(self.live_recipient(message[0])) if message else nullcontext():
            return self._outbox_deliver(row_id, message, agent_fields, nothing, identity_lock)

    def _outbox_deliver(self, row_id, message, agent_fields, nothing, identity_lock) -> bool:
        message_id = None
        now = time.time()
        with self.tx() as c:
            row = c.execute("SELECT * FROM report_outbox WHERE id=?", (row_id,)).fetchone()
            if row is None or row["state"] != "accepted":
                return False
            if row["fallback"] is not None:
                worker = self.get_agent(row["agent_id"])
                if (worker is None or worker.pipeline != "reviewing"
                        or row["delivery"] != f"review {worker.reviewing_since}"):
                    return False
            if message is not None:
                # Prepared for the supervisor it began with: a switch can have moved the worker since.
                message = (self.live_recipient(message[0]), *message[1:])
                parent = self.get_agent(message[0])
                if parent is None:
                    return False
                identity_lock.ensure(parent)
            if c.execute("UPDATE report_outbox SET state='delivered', updated_at=? WHERE id=?"
                         " AND state='accepted'", (now, row_id)).rowcount != 1:
                return False
            ids = []
            if message is not None:
                to, body, sender, held, line = message
                cur = c.execute("INSERT INTO inbox (agent_id, sender_id, body, created_at, held, delivered_at)"
                                " VALUES (?,?,?,?,?,?)",
                                (to, sender, mask(body), now, int(held or line is not None),
                                 now if line is not None else None))
                message_id = int(cur.lastrowid)
                ids.append(f"message {message_id}")
                # A report: whichever row its supervisor claims credits the worker, timed to
                # when the report was received, not to this (perhaps much later) delivery.
                self._record_worker(c, message_id, sender, row["created_at"])
                if line is not None:
                    cur = c.execute("INSERT INTO inbox (agent_id, sender_id, body, created_at) VALUES (?,?,?,?)",
                                    (to, sender, mask(line(message_id)), now))
                    self._record_worker(c, int(cur.lastrowid), sender, row["created_at"])
            if agent_fields:
                cols = ", ".join(f"{k}=?" for k in agent_fields)
                c.execute(f"UPDATE agents SET {cols} WHERE id=?", (*agent_fields.values(), row["agent_id"]))
                if "merge_failed" in agent_fields:
                    self.set_mark_tx(c, row["agent_id"], MERGE_NOTICE, None)
                if agent_fields.get("reviewing_since") is not None:
                    ids.append(f"review {agent_fields['reviewing_since']}")
                    if agent_fields.get("pipeline") == "reviewing":
                        # A new accepted review attempt replaces the previous
                        # escalation before its reviewer can escalate again.
                        c.execute("DELETE FROM agent_marks WHERE agent_id=? AND kind='pipeline-escalated'",
                                  (row["agent_id"],))
            c.execute("UPDATE report_outbox SET delivery=? WHERE id=?",
                      (", ".join(ids) or "nothing to tell", row_id))
            c.execute("UPDATE report_outbox SET state='superseded', updated_at=? WHERE agent_id=? AND id<?"
                      " AND state IN ('received','accepted')", (now, row["agent_id"], row_id))
        if message_id:
            bus.publish_agent(self, "message.queued", message[0], message_id=message_id,
                              sender_id=message[2], held=bool(message[3]))
        if agent_fields and "pipeline" in agent_fields:
            bus.publish_agent(self, "agent.pipeline", row["agent_id"], pipeline=agent_fields["pipeline"],
                              merge_failed=bool(agent_fields.get("merge_failed")))
        return True

    def outbox_review_failed(self, agent_id: str, report: float, reason: str):
        """Reopen only this review's receipt, retaining its claim until the
        fallback message is stored by outbox_deliver. A newer review wins."""
        with self.tx() as c:
            worker = self.get_agent(agent_id)
            if worker is None or worker.pipeline != "reviewing" or worker.reviewing_since != report:
                return None
            row = c.execute("SELECT * FROM report_outbox WHERE agent_id=? AND delivery=?"
                            " AND state IN ('delivered','accepted') ORDER BY id DESC LIMIT 1",
                            (agent_id, f"review {report}")).fetchone()
            if row is None:
                # A review claimed before the outbox existed still needs the
                # same durable, authorized fallback as a newly reported one.
                now = time.time()
                cur = c.execute("INSERT INTO report_outbox (agent_id, digest, payload, is_first, state,"
                                " delivery, fallback, created_at, updated_at)"
                                " VALUES (?,?,?,0,'accepted',?,?,?,?)",
                                (agent_id, f"review:{report}", worker.result or "", f"review {report}",
                                 mask(reason), now, now))
                return c.execute("SELECT * FROM report_outbox WHERE id=?", (cur.lastrowid,)).fetchone()
            c.execute("UPDATE report_outbox SET state='accepted', fallback=?, updated_at=?"
                      " WHERE id=? AND state='delivered' AND delivery=?",
                      (mask(reason), time.time(), row["id"], f"review {report}"))
            return c.execute("SELECT * FROM report_outbox WHERE id=?", (row["id"],)).fetchone()

    def report_received_at(self, agent_id: str, reviewing_since: float | None) -> float | None:
        """When the report whose review claim is ``reviewing_since`` was received (its receipt's
        created_at), or None if no receipt holds that claim."""
        if reviewing_since is None:
            return None
        row = self.conn.execute("SELECT created_at FROM report_outbox WHERE agent_id=? AND delivery=?"
                                " ORDER BY id DESC LIMIT 1", (agent_id, f"review {reviewing_since}")).fetchone()
        return row["created_at"] if row else None

    def outbox_stuck(self, before: float) -> list:
        """Reports received or accepted but not delivered since before ``before``."""
        return self.conn.execute("SELECT * FROM report_outbox WHERE state IN ('received','accepted')"
                                 " AND updated_at < ? ORDER BY id", (before,)).fetchall()

    def outbox_last_delivered_head(self, agent_id: str) -> str | None:
        row = self.conn.execute("SELECT head FROM report_outbox WHERE agent_id=? AND state='delivered'"
                                " AND head != '' ORDER BY id DESC LIMIT 1", (agent_id,)).fetchone()
        return row["head"] if row else None

    def park(self, agent_id: str, cause: str, now: float) -> None:
        """``agent_id`` stopped for provider ``cause`` at ``now``: it is parked
        from then (an open spell keeps its start) until it is next at work."""
        with self.tx() as c:
            c.execute("INSERT INTO agent_stops (agent_id, cause, parked_since) VALUES (?,?,?) "
                      "ON CONFLICT(agent_id) DO UPDATE SET cause=excluded.cause, "
                      "parked_since=COALESCE(agent_stops.parked_since, excluded.parked_since)",
                      (agent_id, cause, now))

    def stop_of(self, agent_id: str, now: float) -> tuple[str | None, float, float | None]:
        """(cause, seconds parked by ``now``, when the open spell began) for
        ``agent_id``: no cause once it was back at work, (None, 0, None) never parked."""
        row = self.conn.execute("SELECT cause, parked_since, parked_seconds FROM agent_stops "
                                "WHERE agent_id=?", (agent_id,)).fetchone()
        if row is None:
            return None, 0.0, None
        since = row["parked_since"]
        open_spell = max(0.0, now - since) if since is not None else 0.0
        return row["cause"], float(row["parked_seconds"] or 0) + open_spell, since

    def note_handover(self, task_id: str, handed_from: str, handovers: int) -> None:
        """Task ``task_id`` takes over from a worker of profile ``handed_from``
        stopped for a provider cause, its work's ``handovers``-th takeover."""
        with self.tx() as c:
            c.execute("INSERT OR REPLACE INTO task_handovers (task_id, handed_from, handovers) "
                      "VALUES (?,?,?)", (task_id, handed_from, int(handovers)))

    def handover_of(self, task_id: str) -> tuple[str | None, int]:
        """(the profile task ``task_id`` took over from, takeovers so far), (None, 0) for none."""
        row = self.conn.execute("SELECT handed_from, handovers FROM task_handovers WHERE task_id=?",
                                (task_id,)).fetchone()
        return (row["handed_from"], int(row["handovers"])) if row else (None, 0)

    def mark(self, agent_id: str, kind: str) -> str | None:
        """The value of ``agent_id``'s ``agent_marks`` row of ``kind``, if any."""
        row = self.conn.execute("SELECT value FROM agent_marks WHERE agent_id=? AND kind=?",
                                (agent_id, kind)).fetchone()
        return row["value"] if row else None

    def set_mark(self, agent_id: str, kind: str, value: str | None) -> None:
        with (nullcontext(self.conn) if self.conn.in_transaction else self.tx()) as c:
            self.set_mark_tx(c, agent_id, kind, value)

    @staticmethod
    def set_mark_tx(c: sqlite3.Connection, agent_id: str, kind: str, value: str | None) -> None:
        if value is None:
            c.execute("DELETE FROM agent_marks WHERE agent_id=? AND kind=?", (agent_id, kind))
        else:
            c.execute("INSERT INTO agent_marks (agent_id, kind, value) VALUES (?,?,?) "
                      "ON CONFLICT(agent_id, kind) DO UPDATE SET value=excluded.value",
                      (agent_id, kind, value))

    def clear_mark_if(self, agent_id: str, kind: str, value: str) -> None:
        """Clear the mark only while it still holds the value the caller set."""
        with self.tx() as c:
            c.execute("DELETE FROM agent_marks WHERE agent_id=? AND kind=? AND value=?", (agent_id, kind, value))

    def claim_mark(self, agent_id: str, kind: str, value: str) -> tuple[bool, str | None]:
        """Like ``claim_note``, for a mark: atomically set it to ``value``
        unless it already is, so only one sweeping process sends that notice.
        Returns whether it won, and the value it replaced (for ``set_mark``
        to undo it when the notice couldn't be sent)."""
        with self.tx() as c:
            row = c.execute("SELECT value FROM agent_marks WHERE agent_id=? AND kind=?",
                            (agent_id, kind)).fetchone()
            if row and row["value"] == value:
                return False, value
            c.execute("INSERT INTO agent_marks (agent_id, kind, value) VALUES (?,?,?) "
                      "ON CONFLICT(agent_id, kind) DO UPDATE SET value=excluded.value",
                      (agent_id, kind, value))
        return True, row["value"] if row else None

    def add_mark(self, agent_id: str, kind: str, value: str) -> bool:
        """Create the mark unless one exists already. Returns whether it did."""
        with (nullcontext(self.conn) if self.conn.in_transaction else self.tx()) as c:
            return bool(c.execute("INSERT INTO agent_marks (agent_id, kind, value) VALUES (?,?,?) "
                                  "ON CONFLICT(agent_id, kind) DO NOTHING", (agent_id, kind, value)).rowcount)

    def swap_mark(self, agent_id: str, kind: str, old: str | None, new: str) -> bool:
        """Set the mark to ``new`` only while it is still ``old`` (None: absent),
        in one write transaction: of processes that read the same ``old``, one wins."""
        with self.tx() as c:
            row = c.execute("SELECT value FROM agent_marks WHERE agent_id=? AND kind=?",
                            (agent_id, kind)).fetchone()
            if (row["value"] if row else None) != old:
                return False
            c.execute("INSERT INTO agent_marks (agent_id, kind, value) VALUES (?,?,?) "
                      "ON CONFLICT(agent_id, kind) DO UPDATE SET value=excluded.value",
                      (agent_id, kind, new))
            return True

    def replace_mark(self, agent_id: str, kind: str, old: str, new: str) -> bool:
        """Set an existing mark from ``old`` to ``new``, never recreating one
        another process retired or changed meanwhile. Returns whether it did."""
        with self.tx() as c:
            return bool(c.execute("UPDATE agent_marks SET value=? WHERE agent_id=? AND kind=? AND value=?",
                                  (new, agent_id, kind, old)).rowcount)

    def retain_unresolved(self, message_id: int, agent_id: str) -> None:
        """A partial pane delivery that may or may not have gone in (agy says
        nothing of what it took in): kept, unresolved (held=2, in neither the
        queue nor the unread mail), so it is never typed in again, offered
        again or counted delivered; read_messages(message_id=...) still shows
        it. Its pane mark is retired, so the queue moves on."""
        with self.tx() as c:
            c.execute("UPDATE inbox SET held=2, delivered_at=NULL WHERE id=? AND agent_id=?",
                      (message_id, agent_id))
            c.execute("DELETE FROM agent_marks WHERE agent_id=? AND kind='pane-delivery'", (agent_id,))

    def claim_stop_mark(self, agent_id: str, kind: str, status_since: float,
                        reopened_at: float | None, *, any_result: bool = False) -> tuple[bool, str | None]:
        """``claim_mark`` for a notice about one stop of an idle agent, the
        one its caller read (``status_since``, ``reopened_at``): won only if
        that stop is still the agent's current one, with no result (or any,
        with ``any_result``: a worker in a fix round keeps its first report's),
        and not claimed yet. A stale read of an older stop neither sends its
        notice nor overwrites a newer stop's mark. Returns whether it won and
        the value it replaced (for ``release_stop_mark``)."""
        value = repr(status_since)
        with self.tx() as c:
            current = c.execute(
                "SELECT 1 FROM agents WHERE id=? AND status='idle' AND (result IS NULL OR ?)"
                " AND COALESCE(status_since, created_at) IS ? AND reopened_at IS ?",
                (agent_id, any_result, status_since, reopened_at)).fetchone()
            if current is None:
                return False, None
            row = c.execute("SELECT value FROM agent_marks WHERE agent_id=? AND kind=?",
                            (agent_id, kind)).fetchone()
            if row and row["value"] == value:
                return False, value
            c.execute("INSERT INTO agent_marks (agent_id, kind, value) VALUES (?,?,?) "
                      "ON CONFLICT(agent_id, kind) DO UPDATE SET value=excluded.value",
                      (agent_id, kind, value))
        return True, row["value"] if row else None

    def claim_mark_at_stop(self, agent_id: str, kind: str, old: str, new: str,
                           status_since: float, reopened_at: float | None) -> bool:
        """``replace_mark`` from ``old`` to ``new``, only while the agent is
        still idle at the stop its caller read (``status_since``,
        ``reopened_at``), with no result and not dismissed: checked in the same
        transaction, so a turn started meanwhile makes the claim fail."""
        with self.tx() as c:
            current = c.execute(
                "SELECT 1 FROM agents WHERE id=? AND status='idle' AND result IS NULL"
                " AND dismissed_at IS NULL AND COALESCE(status_since, created_at) IS ?"
                " AND reopened_at IS ?", (agent_id, status_since, reopened_at)).fetchone()
            if current is None:
                return False
            return bool(c.execute("UPDATE agent_marks SET value=? WHERE agent_id=? AND kind=? AND value=?",
                                  (new, agent_id, kind, old)).rowcount)

    def release_stop_mark(self, agent_id: str, kind: str, status_since: float,
                          previous: str | None) -> None:
        """Undo a ``claim_stop_mark`` whose notice couldn't be sent, only
        while the mark is still the one it claimed."""
        with self.tx() as c:
            if previous is None:
                c.execute("DELETE FROM agent_marks WHERE agent_id=? AND kind=? AND value=?",
                          (agent_id, kind, repr(status_since)))
            else:
                c.execute("UPDATE agent_marks SET value=? WHERE agent_id=? AND kind=? AND value=?",
                          (previous, agent_id, kind, repr(status_since)))

    def release_note(self, agent_id: str, since: float, previous: float | None,
                     *, field: str = "stuck_noted") -> None:
        """Undo ``claim_note`` when the note couldn't be sent, unless a later one replaced it."""
        if field not in ("stuck_noted", "unreported_noted"):
            raise ValueError(f"Not a note field: {field}")
        with self.tx() as c:
            c.execute(f"UPDATE agents SET {field}=? WHERE id=? AND {field} IS ?",
                      (previous, agent_id, since))

    def claim_idle(self, agent_id: str) -> tuple[float, float | None] | None:
        """Atomically flip idle -> processing. Only the caller that wins may type
        into the agent's terminal, so two senders never interleave keystrokes.
        Return (this claim's status_since, the one it replaced) for
        ``unclaim_idle``, or None if already busy."""
        with self.tx() as c:
            row = c.execute("SELECT status_since FROM agents WHERE id=? AND status='idle'", (agent_id,)).fetchone()
            if row is None:
                return None
            claimed_at = time.time()
            c.execute("UPDATE agents SET status='processing', status_since=? WHERE id=?", (claimed_at, agent_id))
        bus.publish_agent(self, "agent.status", agent_id, status="processing")
        return claimed_at, row["status_since"]

    def unclaim_idle(self, agent_id: str, claim: tuple[float, float | None]) -> None:
        """Undo ``claim_idle`` when nothing was delivered: idle again, on the
        same stop as before (no turn ran, and the notices about a stop go by
        its status_since), unless a newer hook or pause has moved the status."""
        with self.tx() as c:
            changed = self._unclaim_idle(c, agent_id, claim)
        if changed:
            bus.publish_agent(self, "agent.status", agent_id, status="idle")

    @staticmethod
    def _unclaim_idle(c: sqlite3.Connection, agent_id: str, claim: tuple[float, float | None]) -> int:
        return c.execute("UPDATE agents SET status='idle', status_since=? "
                         "WHERE id=? AND status='processing' AND status_since=?",
                         (claim[1], agent_id, claim[0])).rowcount

    _STAMP = "status_since = CASE WHEN status = ? THEN status_since ELSE ? END"

    def last_activity(self, root_id: str, before: float) -> float | None:
        """When session ``root_id`` last did anything before ``before``, by
        the event bus (short-lived: None once its events are pruned)."""
        return self.conn.execute("SELECT MAX(ts) FROM events WHERE root_id=? AND ts<?",
                                 (root_id, before)).fetchone()[0]

    def set_status(self, agent_id: str, status: str, only_if: str | None = None, *, deciding: bool = False,
                   noting: Callable[[], None] | None = None) -> None:
        """``noting``: run in the same transaction just before, to record what the old status says.
        ``deciding``: said with a 'waiting' that isn't the person's yet (permission_routing.being_decided),
        so the app doesn't show it as theirs before it reads the row."""
        guard, args = ("", ()) if only_if is None else (" AND status=?", (only_if,))
        # A row already in ``status`` is left as is (its status_since kept),
        # so only a real change is published.
        with self.tx() as c:
            if noting is not None:
                noting()
            changed = c.execute(
                f"UPDATE agents SET {self._STAMP}, status=? WHERE id=? AND status IS NOT ?{guard}",
                (status, time.time(), status, agent_id, status, *args),
            ).rowcount
        if changed:
            bus.publish_agent(self, "agent.status", agent_id, status=status, **({"deciding": True} if deciding else {}))

    def record_errored_turn(self, agent: Agent, ended_at: float) -> bool:
        """Record the transcript's turn end if the worker is still on the observed turn.

        Codex can finish another turn without leaving idle, so its stop time
        advances even then. Reusing the recorded time makes the notice once per stop.
        """
        with self.tx() as c:
            changed = c.execute(
                "UPDATE agents SET status='idle', status_since=? WHERE id=? AND status=? AND status_since IS ?"
                " AND reopened_at IS ? AND session_ref IS ? AND result IS NULL AND dismissed_at IS NULL"
                " AND tmux_window IS ? AND tmux_server IS ?",
                (ended_at, agent.id, agent.status, agent.status_since, agent.reopened_at, agent.session_ref,
                 agent.tmux_window, agent.tmux_server),
            ).rowcount
        if changed and agent.status != "idle":
            bus.publish_agent(self, "agent.status", agent.id, status="idle")
        return bool(changed)

    def claim_exited(self, agent_id: str, from_status: str, failed_why: str, *,
                     observed: Agent | None = None) -> str | None:
        """Atomically mark an agent whose process is gone stopped, if it is
        still in ``from_status`` and not dismissed: 'done' when it has a
        result (read in the same statement, so a report that just landed
        counts), else 'failed' with ``failed_why``. Returns the status set,
        or None when another caller changed the row first: only the caller
        that gets a status back may act on the change. An ``observed`` row
        can already be dismissed; its launch, status timestamp, dismissal
        and result must still match."""
        guard, args = " AND dismissed_at IS NULL", ()
        if observed is not None:
            guard = (" AND created_at=? AND status_since IS ? AND tmux_window IS ? AND tmux_server IS ?"
                     " AND dismissed_at IS ? AND result IS ?")
            args = (observed.created_at, observed.status_since, observed.tmux_window, observed.tmux_server,
                    observed.dismissed_at, observed.result)
        with self.tx() as c:
            changed = c.execute(
                "UPDATE agents SET status_since=?, "
                "failed_why = CASE WHEN result IS NULL THEN ? ELSE failed_why END, "
                "status = CASE WHEN result IS NULL THEN 'failed' ELSE 'done' END "
                f"WHERE id=? AND status=?{guard}",
                (time.time(), failed_why, agent_id, from_status, *args),
            ).rowcount
            status = (c.execute("SELECT status FROM agents WHERE id=?", (agent_id,)).fetchone()[0]
                      if changed else None)
        if status:
            bus.publish_agent(self, "agent.status", agent_id, status=status)
        return status

    def set_result(self, agent_id: str, result: str) -> None:
        with self.tx() as c:
            c.execute("UPDATE agents SET result=? WHERE id=?", (mask(result), agent_id))
        self._publish_result(agent_id)

    def delete_agent(self, agent_id: str, *, opened: bool = True) -> None:
        """``opened`` False: its launch never opened a pane, so the task it was
        registered for has no worker and may start again."""
        tip = self._plan_tip("id", agent_id)
        kept = self._goal_archive_extras(self._GOALS_OF_AGENT, (agent_id,))
        with self._goal_archive_tx(kept) as c:
            if not opened:
                c.execute("DELETE FROM task_launches WHERE agent_id=?", (agent_id,))
                c.execute("DELETE FROM session_switches WHERE new_root_id=? AND state IN ('switching', 'failed')",
                          (agent_id,))
            self._archive_goals(kept)   # before the cascade from agents takes the goal
            # Session retention may drop just the supervisor, keeping its workspace.
            self._close_root_plans(c, agent_id, tip)
            parent = c.execute("SELECT parent_id FROM agents WHERE id=?", (agent_id,)).fetchone()
            if parent and parent[0] and self.task_owner_open(parent[0]):
                # A nested supervisor's session goes on, and so does the work queued for it.
                # A launch under way registers no worker for another caller, so it starts over.
                c.execute(f"{self._UNSTARTED_OWNERS} UPDATE tasks SET caller_id=?, "
                          "state=CASE state WHEN 'starting' THEN 'pending' ELSE state END, started_at=NULL, forced=NULL "
                          f"WHERE {self._UNSTARTED}", (agent_id, parent[0]))
            else:
                self.cancel_unstarted_tasks(agent_id)
            c.execute("DELETE FROM agents WHERE id=?", (agent_id,))
            c.execute("DELETE FROM agent_marks WHERE agent_id=?", (agent_id,))
            c.execute("DELETE FROM report_outbox WHERE agent_id=?", (agent_id,))
            c.execute("DELETE FROM open_items WHERE worker_id=?", (agent_id,))

    # -- open items (brindle.open_items) -----------------------------------

    def add_open_item(self, worker_id: str, supervisor_id: str, kind: str, detail: str, at: float,
                      stop_at: float) -> bool:
        """Open the worker's item. False when it already has one."""
        with self.tx() as c:
            cur = c.execute("INSERT OR IGNORE INTO open_items (worker_id, supervisor_id, kind, detail, opened_at, stop_at)"
                            " VALUES (?,?,?,?,?,?)", (worker_id, supervisor_id, kind, detail, at, stop_at))
        return cur.rowcount == 1

    def get_open_item(self, worker_id: str) -> OpenItem | None:
        row = self.conn.execute("SELECT * FROM open_items WHERE worker_id=?", (worker_id,)).fetchone()
        return _load(OpenItem, row) if row else None

    def open_items(self, supervisor_id: str | None = None) -> list[OpenItem]:
        """Oldest first, every supervisor's unless one is named."""
        sql, args = "SELECT * FROM open_items", ()
        if supervisor_id is not None:
            sql, args = sql + " WHERE supervisor_id=?", (supervisor_id,)
        return [_load(OpenItem, r) for r in self.conn.execute(sql + " ORDER BY opened_at, worker_id", args)]

    def close_open_item(self, worker_id: str) -> bool:
        with self.tx() as c:
            cur = c.execute("DELETE FROM open_items WHERE worker_id=?", (worker_id,))
        return cur.rowcount == 1

    def set_open_item_level(self, worker_id: str, expect: int, level: int) -> bool:
        """Compare-and-set, so of the processes sweeping only one sends a notice."""
        with self.tx() as c:
            cur = c.execute("UPDATE open_items SET level=? WHERE worker_id=? AND level=?",
                            (level, worker_id, expect))
        return cur.rowcount == 1

    def claim_open_item_retire(self, worker_id: str, now: float, expired_before: float) -> bool:
        """Claim taking the worker over, unless a claim newer than
        ``expired_before`` holds it (one that old is a sweep that died)."""
        with self.tx() as c:
            cur = c.execute("UPDATE open_items SET retiring_at=? WHERE worker_id=?"
                            " AND (retiring_at IS NULL OR retiring_at < ?)", (now, worker_id, expired_before))
        return cur.rowcount == 1

    def restart_open_item(self, worker_id: str, now: float) -> None:
        """A takeover held off: the hour starts over, and the claim is let go."""
        with self.tx() as c:
            c.execute("UPDATE open_items SET opened_at=?, retiring_at=NULL WHERE worker_id=?", (now, worker_id))

    def release_open_item_retire(self, worker_id: str) -> None:
        with self.tx() as c:
            c.execute("UPDATE open_items SET retiring_at=NULL WHERE worker_id=?", (worker_id,))

    # -- inbox -------------------------------------------------------------

    def enqueue(self, agent_id: str, body: str, sender_id: str | None,
                notice: bool = False, *, reported_at: float | None = None,
                fold_visuals: bool = True, relaunch_notice: str | None = None,
                generated_startup: bool = False, answer_complete: bool = False) -> int:
        """Queue ``body`` for delivery. ``notice``: it is a pull-mode "new
        messages" notice (noticed_at set), dropped once those are read (read_held).
        ``reported_at``: it is worker ``sender_id``'s report, or carries it, made
        then (see _record_worker). ``fold_visuals=False``: the person's message
        that must not close their open visual prompts (inbox_unfolded).
        ``relaunch_notice`` consumes the matching saved notice in the same write.
        ``generated_startup`` marks launch input that should never be replayed as a later instruction."""
        now = time.time()
        with (nullcontext(self.conn) if self.conn.in_transaction else self.tx()) as c:
            if not generated_startup:
                agent_id = self.live_recipient(agent_id)
            cur = c.execute(
                "INSERT INTO inbox (agent_id, sender_id, body, created_at, noticed_at) VALUES (?,?,?,?,?)",
                (agent_id, sender_id, mask(body), now, now if notice else None),
            )
            message_id = int(cur.lastrowid)
            if answer_complete:
                c.execute("INSERT INTO inbox_answer_complete (message_id) VALUES (?)", (message_id,))
            if reported_at is not None:
                self._record_worker(c, message_id, sender_id, reported_at)
            if not fold_visuals:
                c.execute("INSERT INTO inbox_unfolded (message_id) VALUES (?)", (message_id,))
            consumed = None
            if relaunch_notice is not None:
                if c.execute("DELETE FROM agent_marks WHERE agent_id=? AND kind=? AND value=?",
                             (agent_id, RELAUNCH_WAIT_NOTICE, relaunch_notice)).rowcount:
                    consumed = relaunch_notice
            if generated_startup:
                c.execute("INSERT INTO inbox_startup (message_id, relaunch_notice) VALUES (?, ?)",
                          (message_id, consumed))
        if not notice:
            bus.publish_agent(self, "message.queued", agent_id, message_id=message_id,
                              sender_id=sender_id)
        return message_id

    def mark_delivered(self, message_id: int) -> None:
        with (nullcontext(self.conn) if self.conn.in_transaction else self.tx()) as c:
            c.execute("UPDATE inbox SET delivered_at=? WHERE id=?", (time.time(), message_id))

    def claim_delivery(self, message_id: int, *, recipient: str | None = None) -> float | None:
        """Mark one queued message delivered before a transport sends it, so no
        other path (read_messages, the waiter, a pane delivery) takes it too.
        Returns the claim's time, or None if another path already had it: one
        that delivered it, or a pane delivery typing it (its row stays
        undelivered while its mark owns it). A supervisor restart or pending
        worker switch also holds the recipient's queue. Until
        ``finish_delivery`` or ``release_delivery``, the send counts as in
        flight (_deliveries_in_flight), so no restart stops the recipient under it."""
        now = time.time()
        with self.tx() as c:
            row = c.execute("SELECT agent_id, held FROM inbox WHERE id=? AND delivered_at IS NULL",
                            (message_id,)).fetchone()
            if (row is None or (recipient is not None and (row["agent_id"] != recipient or row["held"]))
                    or _pane_delivery_message(c, row["agent_id"]) == message_id
                    or self.queue_held(row["agent_id"], now)):
                return None
            c.execute("UPDATE inbox SET delivered_at=? WHERE id=?", (now, message_id))
            c.execute("INSERT OR REPLACE INTO agent_marks (agent_id, kind, value) VALUES (?, ?, ?)",
                      (row["agent_id"], f"{INBOX_SEND}{message_id}", json.dumps({"at": now})))
        return now

    def finish_delivery(self, message_id: int) -> None:
        """A claimed send (claim_delivery) is over, sent or put back: no longer in flight."""
        with self.tx() as c:
            c.execute("DELETE FROM agent_marks WHERE kind=?", (f"{INBOX_SEND}{message_id}",))

    def release_delivery(self, message_id: int, claimed_at: float) -> None:
        """Put back a message whose send failed, only if the claim is still this one's."""
        with self.tx() as c:
            row = c.execute("SELECT agent_id FROM inbox WHERE id=? AND delivered_at=?",
                            (message_id, claimed_at)).fetchone()
            if row is not None:
                self._requeue_tx(c, message_id, row["agent_id"])
        self.finish_delivery(message_id)

    # A supervisor's handoff to another, sent by an older brindle that held it
    # behind an unrelated notice: neither a notice nor a Stop's reminder covered
    # it, so nothing would wake its recipient for it.

    def stranded_handoff(self, agent_id: str, before: float) -> Message | None:
        """The oldest such handoff held since ``before``. None while something
        of the person's or brindle's own is queued, which goes first, or a
        notice queued since ``before`` may still get it read."""
        row = self.conn.execute(
            "SELECT m.* FROM inbox m JOIN agents a ON a.id=m.agent_id JOIN agents s ON s.id=m.sender_id "
            "WHERE m.agent_id=? AND m.held=1 AND m.delivered_at IS NULL AND m.noticed_at IS NULL "
            "AND m.created_at<=? AND (m.created_at>COALESCE(a.stop_reminded_at,0) OR EXISTS "
            "(SELECT 1 FROM agent_marks k WHERE k.agent_id=a.id AND k.kind='handoff-retry' "
            "AND k.value=CAST(m.id AS TEXT))) "
            "AND s.id<>a.id AND s.mode='interactive' AND s.parent_id IS NULL "
            "AND NOT EXISTS (SELECT 1 FROM inbox q WHERE q.agent_id=a.id AND q.delivered_at IS NULL "
            "AND COALESCE(q.held,0)=0 AND ((q.noticed_at IS NULL AND (q.sender_id IS NULL OR q.sender_id=?)) "
            "OR (q.noticed_at IS NOT NULL AND q.created_at>?))) ORDER BY m.id LIMIT 1",
            (agent_id, before, PERSON_SENDER, before),
        ).fetchone()
        return _load(Message, row) if row else None

    def resend_stranded(self, agent_id: str, before: float, render: Callable[[Message], str], *,
                        pane_mark: Callable[[Message], str] | None = None,
                        inbox_send: bool = False) -> tuple[Message, Message] | None:
        """Replace the ``stranded_handoff`` with an ordinary message carrying
        ``render`` of it, the original kept as read. Returns the new message
        and the original (for ``withdraw_resent``), or None.

        With ``pane_mark`` (as in ``pop_pending``) or ``inbox_send`` (as in
        ``claim_delivery``) the new message is born claimed by that send, so no
        other path ever sees it queued. With neither it is queued.

        An ``inbox_send`` leaves the original unread until ``finish_resent``:
        unlike a queued row or a pane's mark, nothing would take up the send of
        a process that died in it, so a repeat is risked rather than a loss."""
        now = time.time()
        with self.tx() as c:
            if _pane_delivery_message(c, agent_id) is not None or self.queue_held(agent_id, now):
                return None
            held = self.stranded_handoff(agent_id, before)
            if held is None:
                return None
            cur = c.execute("INSERT INTO inbox (agent_id, sender_id, body, created_at, delivered_at) "
                            "VALUES (?,?,?,?,?)",
                            (agent_id, held.sender_id, mask(render(held)), now, now if inbox_send else None))
            msg = _load(Message, c.execute("SELECT * FROM inbox WHERE id=?", (cur.lastrowid,)).fetchone())
            if inbox_send:
                c.execute("INSERT INTO agent_marks (agent_id, kind, value) VALUES (?,?,?)",
                          (agent_id, f"{INBOX_SEND}{msg.id}", json.dumps({"at": now})))
            else:
                c.execute("UPDATE inbox SET delivered_at=? WHERE id=?", (now, held.id))
                c.execute("DELETE FROM agent_marks WHERE agent_id=? AND kind='handoff-retry'", (agent_id,))
                if pane_mark is not None:
                    c.execute("INSERT OR REPLACE INTO agent_marks (agent_id, kind, value) "
                              "VALUES (?,'pane-delivery',?)", (agent_id, pane_mark(msg)))
        bus.publish_agent(self, "message.queued", agent_id, message_id=msg.id, sender_id=msg.sender_id)
        return msg, held

    def finish_resent(self, msg: Message, original: Message) -> None:
        """A ``resend_stranded`` inbox send went: only now is the original read."""
        with self.tx() as c:
            c.execute("UPDATE inbox SET delivered_at=? WHERE id=? AND delivered_at IS NULL",
                      (time.time(), original.id))
            c.execute("DELETE FROM agent_marks WHERE kind=? OR (agent_id=? AND kind='handoff-retry')",
                      (f"{INBOX_SEND}{msg.id}", msg.agent_id))

    def withdraw_resent(self, msg: Message, original: Message) -> None:
        """Undo a ``resend_stranded`` whose send failed: the original is held
        unread again (unless it was read meanwhile), and nothing stays queued
        ahead of other mail. A Stop's reminder given since the claim doesn't
        count as covering it: a mark keeps it a ``stranded_handoff``, leaving
        the time that spaces out reminders alone. One partly
        typed into the pane stays its mark's to finish, like any other."""
        with self.tx() as c:
            self._drop_unwritten_pane_mark(c, msg.agent_id, msg.id)
            if _pane_delivery_message(c, msg.agent_id) == msg.id:
                return
            c.execute("DELETE FROM agent_marks WHERE kind=?", (f"{INBOX_SEND}{msg.id}",))
            c.execute("DELETE FROM inbox WHERE id=?", (msg.id,))
            # An inbox send (born delivered) never marked the original read: a read in its tick is the agent's own.
            if msg.delivered_at is None:
                if c.execute("SELECT 1 FROM inbox WHERE id=? AND delivered_at=?",
                             (original.id, msg.created_at)).fetchone():
                    self._requeue_tx(c, original.id, msg.agent_id)
            c.execute("INSERT OR REPLACE INTO agent_marks (agent_id, kind, value) "
                      "SELECT id, 'handoff-retry', ? FROM agents WHERE id=? AND stop_reminded_at>=?",
                      (str(original.id), msg.agent_id, original.created_at))

    # -- permission requests left to the person (brindle.permissions) --

    def add_permission_request(self, agent_id: str, tool_use_id: str, request: str, reason: str,
                               suggestions: str | None = None, channel: str | None = None,
                               hold_until: float | None = None) -> None:
        """Record a request (for the inbox and the supervisor; never an answer)."""
        with self.tx() as c:
            c.execute("INSERT OR REPLACE INTO permission_requests (agent_id, tool_use_id, request, "
                      "reason, created_at, suggestions, channel, hold_until) VALUES (?,?,?,?,?,?,?,?)",
                      (agent_id, tool_use_id, request, reason, time.time(), suggestions, channel, hold_until))

    def permission_requests_of(self, agent_id: str) -> list[sqlite3.Row]:
        """The agent's recorded requests, oldest first."""
        return self.conn.execute("SELECT * FROM permission_requests WHERE agent_id=? ORDER BY created_at, rowid",
                                 (agent_id,)).fetchall()

    def hook_permission_request(self, agent_id: str) -> sqlite3.Row | None:
        """The request the agent's hook holds for the app's (or its supervisor's) answer, if any."""
        return self.conn.execute("SELECT * FROM permission_requests WHERE agent_id=? "
                                 "AND channel IN ('hook', 'supervisor') "
                                 "ORDER BY created_at DESC, tool_use_id LIMIT 1", (agent_id,)).fetchone()

    def update_permission_request(self, agent_id: str, tool_use_id: str, **fields) -> None:
        """Set ``channel``, ``hold_until`` or ``answer`` (a record of what the
        person answered: brindle never reads it as one) on a request."""
        cols = [c for c in fields if c in ("channel", "hold_until", "answer")]
        with self.tx() as c:
            c.execute(f"UPDATE permission_requests SET {', '.join(f'{k}=?' for k in cols)} "
                      "WHERE agent_id=? AND tool_use_id=?", (*(fields[k] for k in cols), agent_id, tool_use_id))

    def finish_hook_permission(self, agent_id: str, request_id: str, answer: str | None,
                               pane_digest: str | None = None) -> None:
        """Settle this hook's request and retire its waiting spell if answered."""
        moved = False
        with self.tx() as c:
            changed = c.execute(
                "UPDATE permission_requests SET channel=?, answer=? WHERE agent_id=? AND tool_use_id=? "
                "AND channel IN ('hook', 'supervisor')",
                ("answered" if answer else "prompt", answer, agent_id, request_id),
            ).rowcount
            if changed and answer:
                moved = self._retire_pane_wait(c, agent_id, pane_digest)
        if moved:
            bus.publish_agent(self, "agent.status", agent_id, status="processing")

    def finish_pane_permission(self, agent_id: str) -> None:
        with self.tx() as c:
            moved = self._retire_pane_wait(c, agent_id, None)
        if moved:
            bus.publish_agent(self, "agent.status", agent_id, status="processing")

    def finish_pane_question(self, agent: Agent, question_token: str) -> None:
        """Retire the waiting spell and remember the menu until the pane moves on."""
        with self.tx() as c:
            current = self.get_agent(agent.id)
            moved = (current is not None and current.status_since == agent.status_since
                     and self._retire_pane_wait(c, agent.id, question_token, mark=ANSWERED_QUESTION_PANE))
        if moved:
            bus.publish_agent(self, "agent.status", agent.id, status="processing")

    @staticmethod
    def _retire_pane_wait(c: sqlite3.Connection, agent_id: str, pane_digest: str | None,
                          *, mark: str = ANSWERED_PERMISSION_PANE) -> bool:
        now = time.time()
        moved = bool(c.execute(
            "UPDATE agents SET status='processing', status_since=? WHERE id=? AND status='waiting' "
            "AND NOT EXISTS (SELECT 1 FROM permission_requests WHERE agent_id=agents.id "
            "AND channel IN ('hook', 'supervisor'))",
            (now, agent_id),
        ).rowcount)
        if moved and pane_digest is None:
            c.execute("DELETE FROM agent_marks WHERE agent_id=? AND kind=?",
                      (agent_id, mark))
        elif moved:
            c.execute(
                "INSERT OR REPLACE INTO agent_marks (agent_id, kind, value) VALUES (?,?,?)",
                (agent_id, mark, json.dumps([now, pane_digest])),
            )
        return moved

    def pop_permission_request(self, agent_id: str, matches) -> sqlite3.Row | None:
        """Remove and return the agent's oldest recorded request ``matches(row)`` holds for."""
        with self.tx() as c:
            rows = c.execute("SELECT * FROM permission_requests WHERE agent_id=? "
                             "ORDER BY created_at, rowid", (agent_id,)).fetchall()
            row = next((r for r in rows if matches(r)), None)
            if row is not None:
                c.execute("DELETE FROM permission_requests WHERE agent_id=? AND tool_use_id=?",
                          (agent_id, row["tool_use_id"]))
        return row

    def latest_permission_request(self, agent_id: str) -> sqlite3.Row | None:
        """The newest recorded request still waiting on an answer."""
        return self.conn.execute("SELECT * FROM permission_requests WHERE agent_id=? "
                                 "AND channel IS NOT 'answered' ORDER BY created_at DESC, rowid DESC LIMIT 1",
                                 (agent_id,)).fetchone()

    def clear_permission_requests(self, agent_id: str, *, keep_terminal: bool = False) -> None:
        """Forget the agent's requests, but for a subagent's that a hook still
        holds: it runs on past its worker's turn, and a hold whose row goes reads
        that as its CLI's prompt having taken a request no prompt shows
        (agents._await_app_answer). One whose hook died is 'prompt' once the
        Inbox sees its hold gone (service.inbox.pending_permissions), and goes then.
        Normal turn completion keeps terminal approvals: the person executes
        the command after reading that turn's reply. The CLI consumes them;
        failure cleanup and agent deletion still remove them."""
        with self.tx() as c:
            for row in c.execute("SELECT tool_use_id, request, channel FROM permission_requests "
                                 "WHERE agent_id=?", (agent_id,)).fetchall():
                if keep_terminal and row["channel"] == "terminal":
                    continue
                if not (row["channel"] in ("hook", "supervisor") and request_subagent(row)):
                    c.execute("DELETE FROM permission_requests WHERE agent_id=? AND tool_use_id=?",
                              (agent_id, row["tool_use_id"]))

    def discard_pending_startup(self, agent_id: str) -> None:
        """Discard a retired launch's input in the same transaction as its switch."""
        with (nullcontext(self.conn) if self.conn.in_transaction else self.tx()) as c:
            rows = c.execute("SELECT m.id, s.relaunch_notice FROM inbox m JOIN inbox_startup s ON s.message_id=m.id "
                             "WHERE m.agent_id=? AND m.delivered_at IS NULL ORDER BY m.id", (agent_id,)).fetchall()
            notices = "\n\n".join(r["relaunch_notice"] for r in rows if r["relaunch_notice"])
            if notices:
                c.execute("INSERT INTO agent_marks (agent_id, kind, value) VALUES (?, ?, ?) "
                          "ON CONFLICT(agent_id, kind) DO UPDATE SET value=excluded.value || char(10, 10) || value",
                          (agent_id, RELAUNCH_WAIT_NOTICE, notices))
            c.executemany("DELETE FROM inbox WHERE id=?", ((r["id"],) for r in rows))

    def pop_pending(self, agent_id: str, pane_mark: Callable[[Message], str] | None = None,
                    waiter_pid: int | None = None, *, message_id: int | None = None) -> Message | None:
        """Atomically claim launch input ahead of ordinary mail, oldest first within each. None while
        a pane delivery holds the queue (agents._resume_pane_delivery goes first).
        ``pane_mark``: the claim is a pane delivery's, whose mark (what this
        returns for the message) owns the undelivered row from here on, so a
        process that dies before its first write loses nothing. ``waiter_pid``:
        the claim is that waiter's, recorded with it (see ``waiter_claims``).
        ``message_id`` restricts the claim to a checkpoint's original inbox row.
        A supervisor restart or pending worker switch also holds the queue."""
        with self.tx() as c:
            if _pane_delivery_message(c, agent_id) is not None or self.queue_held(agent_id):
                return None
            row = c.execute(
                "SELECT * FROM inbox WHERE agent_id=? AND delivered_at IS NULL "
                "AND COALESCE(held,0)=0" + (" AND id=?" if message_id is not None else "") +
                " ORDER BY EXISTS (SELECT 1 FROM inbox_startup WHERE message_id=inbox.id) DESC, id LIMIT 1",
                (agent_id, message_id) if message_id is not None else (agent_id,),
            ).fetchone()
            if not row:
                return None
            msg = _load(Message, row)
            if pane_mark is None:
                c.execute("UPDATE inbox SET delivered_at=? WHERE id=?", (time.time(), row["id"]))
            else:
                c.execute("INSERT INTO agent_marks (agent_id, kind, value) VALUES (?,'pane-delivery',?)"
                          " ON CONFLICT(agent_id, kind) DO UPDATE SET value=excluded.value",
                          (agent_id, pane_mark(msg)))
            if waiter_pid is not None:
                kind = f"{WAITER_CLAIM}{waiter_pid}"
                held = c.execute("SELECT value FROM agent_marks WHERE agent_id=? AND kind=?",
                                 (agent_id, kind)).fetchone()
                ids = (json.loads(held["value"])["ids"] if held else []) + [msg.id]
                c.execute("INSERT INTO agent_marks (agent_id, kind, value) VALUES (?,?,?)"
                          " ON CONFLICT(agent_id, kind) DO UPDATE SET value=excluded.value",
                          (agent_id, kind, json.dumps({"pid": waiter_pid, "at": time.time(), "ids": ids})))
            return msg

    def waiter_claims(self, agent_id: str | None = None) -> list[sqlite3.Row]:
        """Mail a waiter (brindle.wake) has taken and not finished handing
        over: the rows read delivered, so nothing else offers them, and this
        record is what lets them be recovered if it dies holding them."""
        sql, args = f"SELECT agent_id, kind, value FROM agent_marks WHERE kind LIKE '{WAITER_CLAIM}%'", ()
        if agent_id is not None:
            sql, args = sql + " AND agent_id=?", (agent_id,)
        return self.conn.execute(sql, args).fetchall()

    def reclaim_waiter_claim(self, agent_id: str, kind: str, value: str) -> bool:
        """Put an abandoned waiter's mail back in the queue, the same rows, if
        its claim is still ``value``."""
        with self.tx() as c:
            if not c.execute("DELETE FROM agent_marks WHERE agent_id=? AND kind=? AND value=?",
                             (agent_id, kind, value)).rowcount:
                return False
            for i in json.loads(value)["ids"]:
                self._requeue_tx(c, i, agent_id)
        return True

    def settle_pane_delivery(self, agent_id: str, saved: str, *, ambiguous: bool = False) -> bool:
        """Retire a pane delivery whose window is gone, atomically and only
        if its mark is still ``saved``: sent counts as delivered, unknown is
        kept unresolved (see ``retain_unresolved``), any other row is queued.
        ``ambiguous``: the caller found a written body nothing settles: unknown too."""
        state = json.loads(saved)
        with self.tx() as c:
            if not c.execute("DELETE FROM agent_marks WHERE agent_id=? AND kind='pane-delivery' AND value=?",
                             (agent_id, saved)).rowcount:
                return False
            if state.get("stage") == "submitted":
                c.execute("UPDATE inbox SET delivered_at=? WHERE id=? AND agent_id=?",
                          (time.time(), state.get("message_id"), agent_id))
            elif state.get("turn_started") or state.get("entered") or ambiguous:
                c.execute("UPDATE inbox SET held=2, delivered_at=NULL WHERE id=? AND agent_id=?",
                          (state.get("message_id"), agent_id))
        return True

    def marks_of_kind(self, kind: str) -> list[sqlite3.Row]:
        """Every ``agent_marks`` row of ``kind``."""
        return self.conn.execute("SELECT agent_id, value FROM agent_marks WHERE kind=?", (kind,)).fetchall()

    def pane_delivery_holds(self, agent_id: str) -> bool:
        """Whether a pane delivery's mark is holding ``agent_id``'s queue."""
        return _pane_delivery_message(self.conn, agent_id) is not None

    def restart_holding(self, agent_id: str) -> bool:
        """Whether a supervisor restart holds ``agent_id``'s queue (RESTART_HOLD)."""
        return _restart_holds(self.conn, agent_id)

    def queue_held(self, agent_id: str, now: float | None = None) -> bool:
        """Whether mail must wait for a restart, Claude's startup prompt or a
        quota switch: the supervisor the switch leaves live gets it."""
        if self.quota_switching(agent_id):
            return True
        launch = self.conn.execute(
            "SELECT 1 FROM agent_marks m JOIN agents a ON a.id=m.agent_id "
            "WHERE m.agent_id=? AND m.kind=? AND m.value LIKE ? "
            "AND a.provider='claude' AND COALESCE(a.headless,0)=0",
            (agent_id, CLAUDE_LAUNCH, ARGV_PENDING + "%"),
        ).fetchone()
        return launch is not None or _restart_holds(self.conn, agent_id, now)

    def quota_switching(self, agent_id: str) -> bool:
        return self.conn.execute("SELECT 1 FROM provider_switches WHERE root_id=? AND state='switching'",
                                 (agent_id,)).fetchone() is not None

    def unused_launch(self, agent_id: str) -> bool:
        """Whether this is a supervisor a quota switch or a handover launched
        and gave no work, or the old one a handover has yet to stop: brindle's
        to stop. One the person has resumed since is theirs: a switch's is
        then in another pane than it was launched in, a handover's has lost
        its mark (sessions.STOP_OWED)."""
        if self.mark(agent_id, "handover-stop") is not None:
            return True
        return self.conn.execute(
            "SELECT 1 FROM provider_switches s JOIN agents a ON a.id=s.new_root_id WHERE a.id=? "
            f"AND s.state IN ('switching', 'failed', 'dismissed') AND (COALESCE(a.tmux_window, '')='' OR s.pause_pending={self.PANE})",
            (agent_id,)).fetchone() is not None

    def manual_switch_open(self, agent_id: str) -> bool:
        """Whether a manual provider switch of this session has begun and not
        finished. It pauses the session first, so nobody is at work until it
        ends, and mail for either supervisor waits for the one it leaves."""
        return self.conn.execute(
            "SELECT 1 FROM session_switches WHERE (root_id=? OR new_root_id=?) "
            "AND state IN ('switching', 'handed_over', 'resuming')", (agent_id, agent_id)).fetchone() is not None

    # An agent's launched process, as SQL on ``agents a``: a resume opens another pane.
    PANE = "COALESCE(a.tmux_server, '') || '|' || COALESCE(a.tmux_window, '')"

    def live_recipient(self, agent_id: str) -> str:
        """Who gets mail sent to ``agent_id``: see ``live_recipient_tx``."""
        return self.live_recipient_tx(self.conn, agent_id)

    @classmethod
    def live_recipient_tx(cls, c: sqlite3.Connection, agent_id: str) -> str:
        """The supervisor that took ``agent_id``'s work in a provider switch,
        quota or manual, however many switches on, while the old one is stopped
        or about to be (its own hooks may still say it's at work). One the
        person has resumed since gets its own mail, and so does everyone else.
        Ask in the transaction that writes the inbox row."""
        seen = {agent_id}
        while True:
            row = c.execute(
                "SELECT n.id FROM agents a JOIN agent_marks m ON m.agent_id=a.id AND m.kind='session-transferred-to' "
                "JOIN agents n ON n.id=m.value WHERE a.id=? "
                "AND (EXISTS (SELECT 1 FROM provider_switches s WHERE s.root_id=a.id AND s.state='done' "
                f"AND (a.status='paused' OR s.pause_pending={cls.PANE})) "
                "OR (a.status='paused' AND EXISTS (SELECT 1 FROM session_switches s WHERE s.root_id=a.id "
                "AND s.state IN ('handed_over', 'resuming', 'done'))))",
                (agent_id,)).fetchone()
            if row is None or row["id"] in seen:
                return agent_id
            agent_id = row["id"]
            seen.add(agent_id)

    def deliveries_in_flight(self, agent_id: str) -> bool:
        """Whether mail to ``agent_id`` is part way to it: a pane delivery
        typing it, or a waiter that took it and hasn't finished handing it over."""
        return _deliveries_in_flight(self.conn, agent_id)

    @staticmethod
    def _pane_written(state: dict) -> bool:
        """Whether a pane delivery's mark says something of it may be in the
        composer: a recorded stage, or a first write begun whose outcome was
        never recorded ("writing", set just before it: agents._paste_message)."""
        return state.get("stage") is not None or bool(state.get("writing"))

    @classmethod
    def _drop_unwritten_pane_mark(cls, c: sqlite3.Connection, agent_id: str, message_id: int) -> None:
        """A claim given up before its first write has nothing left to resume."""
        row = c.execute("SELECT value FROM agent_marks WHERE agent_id=? AND kind='pane-delivery'",
                        (agent_id,)).fetchone()
        if row is not None:
            state = json.loads(row["value"])
            if state.get("message_id") == message_id and not cls._pane_written(state):
                c.execute("DELETE FROM agent_marks WHERE agent_id=? AND kind='pane-delivery'", (agent_id,))

    @classmethod
    def _requeue_tx(cls, c: sqlite3.Connection, message_id: int, agent_id: str) -> None:
        """Put a message claimed for ``agent_id`` back in the queue. A provider
        switch moves only unread mail, so one that finished while this was being
        sent left it behind: it goes to the supervisor that has the session now."""
        live = cls.live_recipient_tx(c, agent_id)
        row = c.execute("UPDATE inbox SET delivered_at=NULL, agent_id=? WHERE id=? AND agent_id=? "
                        "RETURNING body, sender_id", (live, message_id, agent_id)).fetchone()
        if row is not None and live != agent_id:
            cls.move_full_text_tx(c, row, agent_id, live)

    @staticmethod
    def move_full_text_tx(c: sqlite3.Connection, row: sqlite3.Row, old_id: str, new_id: str) -> None:
        """agents._message_text stores a long report's full text as already
        delivered: it follows ``row``, the one-liner that names it, to ``new_id``."""
        pointer = re.search(r" \(full text: read_messages\(message_id=([0-9]{1,19})\)\)$", row["body"])
        if pointer:
            c.execute("UPDATE inbox SET agent_id=? WHERE id=? AND agent_id=? AND sender_id IS ? "
                      "AND held=1 AND delivered_at IS NOT NULL", (new_id, pointer[1], old_id, row["sender_id"]))

    def release_pending(self, message_id: int, agent_id: str) -> None:
        """Put a message pop_pending claimed back in the queue, as it was."""
        with self.tx() as c:
            self._requeue_tx(c, message_id, agent_id)
            self._drop_unwritten_pane_mark(c, agent_id, message_id)

    def hold_native_recovery(self, agent_id: str, message_ids: list[int]) -> None:
        """Preserve the inputs and block fresh execution until the checkpoint commits."""
        with self.tx() as c:
            c.execute("INSERT OR REPLACE INTO agent_marks (agent_id, kind, value) VALUES (?,?,?)",
                      (agent_id, NATIVE_RECOVERY, ""))
            c.executemany("UPDATE inbox SET delivered_at=NULL WHERE agent_id=? AND id=?",
                          [(agent_id, mid) for mid in message_ids])

    def checkpoint_native_recovery(self, agent_id: str, checkpoint: str, drained_ids: list[int]) -> None:
        """Commit the masked checkpoint together with the inputs already in it."""
        with self.tx() as c:
            c.execute("UPDATE agent_marks SET value=? WHERE agent_id=? AND kind=?",
                      (checkpoint, agent_id, NATIVE_RECOVERY))
            now = time.time()
            c.executemany("UPDATE inbox SET delivered_at=? WHERE agent_id=? AND id=?",
                          [(now, agent_id, mid) for mid in drained_ids])

    PANE_STAGES = (None, "lead", "body", "submitted")

    def record_pane_delivery(self, message_id: int, agent_id: str, state: str,
                             create: bool = True) -> dict | None:
        """A partial external write is pending, owned by its durable pane mark.

        Publish both together so even a process exit before the caller unwinds
        leaves the message visible and unavailable to ordinary queue readers.
        ``state`` is merged into the delivery's current mark, which hooks add
        to meanwhile (an acknowledgement, a turn started): their fields kept,
        its stage never moved back. A mark that is gone is never recreated
        unless ``create`` (a delivery's first write), nor one for another
        message replaced. Returns the merged state, or None.
        """
        new = json.loads(state)
        with self.tx() as c:
            row = c.execute("SELECT value FROM agent_marks WHERE agent_id=? AND kind='pane-delivery'",
                            (agent_id,)).fetchone()
            if row is None and not create:
                return None
            merged = new
            if row is not None:
                old = json.loads(row["value"])
                if old.get("message_id") != message_id:
                    return None
                stage = max(old.get("stage"), new.get("stage"), key=self.PANE_STAGES.index)
                merged = {**old, **new, "stage": stage}
            if not c.execute("UPDATE inbox SET delivered_at=NULL WHERE id=? AND agent_id=?",
                             (message_id, agent_id)).rowcount:
                return None
            c.execute("INSERT INTO agent_marks (agent_id, kind, value) VALUES (?,'pane-delivery',?)"
                      " ON CONFLICT(agent_id, kind) DO UPDATE SET value=excluded.value",
                      (agent_id, json.dumps(merged)))
        return merged

    def requeue_claimed(self, message_id: int, agent_id: str, claim: tuple[float, float | None]) -> None:
        """Release the caller's failed delivery claim without creating a second message.

        Restore idle only if this delivery still owns the processing status
        (see ``unclaim_idle``); a newer hook or pause must keep its status.
        Both releases are atomic.
        """
        with self.tx() as c:
            self._requeue_tx(c, message_id, agent_id)
            self._drop_unwritten_pane_mark(c, agent_id, message_id)
            changed = self._unclaim_idle(c, agent_id, claim)
        if changed:
            bus.publish_agent(self, "agent.status", agent_id, status="idle")

    def drop_pending(self, agent_id: str, sender_id: str) -> int:
        with self.tx() as c:
            cur = c.execute(
                "DELETE FROM inbox WHERE agent_id=? AND sender_id=? AND delivered_at IS NULL",
                (agent_id, sender_id),
            )
            return cur.rowcount

    def person_delivery(self, agent_id: str, prompt: str, within: float = 120.0) -> bool:
        """A person message already handled at send time, including a paste whose
        prompt hook beat the final delivery write."""
        text = prompt.strip()
        if not text.startswith(PERSON_LEAD):
            return False
        body = text[len(PERSON_LEAD):].strip()
        pane = _pane_delivery_message(self.conn, agent_id)
        rows = self.conn.execute(
            "SELECT body FROM inbox WHERE agent_id=? AND sender_id=? AND (delivered_at>? OR id=?)",
            (agent_id, PERSON_SENDER, time.time() - within, pane))
        return any(row["body"].strip() == body for row in rows)

    def recently_delivered(self, agent_id: str, body: str, within: float = 120.0) -> bool:
        """Whether ``body`` is a message brindle delivered to the agent just now,
        whole or as its one line (agents.one_line), which names its id."""
        want = body.strip()
        if not want:
            return False
        rows = self.conn.execute(
            "SELECT id, body FROM inbox WHERE agent_id=? AND delivered_at > ?",
            (agent_id, time.time() - within),
        )
        return any(r[1].strip() == want
                   or want.endswith(f"(full text: read_messages(message_id={r[0]}))") for r in rows)

    def delivered_since(self, agent_id: str, since: float) -> bool:
        """Whether brindle delivered any message to the agent after ``since``."""
        row = self.conn.execute(
            "SELECT 1 FROM inbox WHERE agent_id=? AND delivered_at > ? LIMIT 1", (agent_id, since),
        ).fetchone()
        return row is not None

    def message_settled(self, message_id: int) -> bool:
        """Whether queued message ``message_id`` is no longer waiting to go in:
        delivered, kept unresolved, held for read_messages, or gone."""
        row = self.conn.execute("SELECT delivered_at, held FROM inbox WHERE id=?", (message_id,)).fetchone()
        return row is None or row["delivered_at"] is not None or bool(row["held"])

    def pending_count(self, agent_id: str) -> int:
        row = self.conn.execute(
            "SELECT COUNT(*) FROM inbox WHERE agent_id=? AND delivered_at IS NULL "
            "AND COALESCE(held,0)=0", (agent_id,)
        ).fetchone()
        return int(row[0])

    def oldest_pending(self, agent_id: str) -> float | None:
        """When the oldest message ``pending_count`` counts was queued."""
        row = self.conn.execute(
            "SELECT MIN(created_at) FROM inbox WHERE agent_id=? AND delivered_at IS NULL "
            "AND COALESCE(held,0)=0", (agent_id,)
        ).fetchone()
        return row[0]

    # Pull mode: messages held for the agent to read with read_messages.

    def enqueue_held(self, agent_id: str, body: str, sender_id: str | None,
                     publish: bool = True) -> int:
        """Keep ``body`` for read_messages. ``publish=False``: it is only the
        full text of a message delivered as another row, so no event."""
        with (nullcontext(self.conn) if self.conn.in_transaction else self.tx()) as c:
            agent_id = self.live_recipient(agent_id)
            cur = c.execute(
                "INSERT INTO inbox (agent_id, sender_id, body, created_at, held) VALUES (?,?,?,?,1)",
                (agent_id, sender_id, mask(body), time.time()),
            )
            message_id = int(cur.lastrowid)
        if publish:
            bus.publish_agent(self, "message.queued", agent_id, message_id=message_id,
                              sender_id=sender_id, held=True)
        return message_id

    @staticmethod
    def _record_worker(c, message_id: int, worker_id: str | None, reported_at: float) -> None:
        # The worker as it is now (its profile and branch) and its time from start to report.
        c.execute(
            "INSERT INTO inbox_workers (message_id, profile, branch, seconds)"
            " SELECT ?, a.profile, w.branch, MAX(0, ? - a.created_at) FROM agents a"
            " JOIN workspaces w ON w.id = a.workspace_id WHERE a.id = ?",
            (message_id, reported_at, worker_id),
        )

    def message_folds(self, message_id: int) -> bool:
        """Whether the person's message ``message_id`` may close their open visual prompts."""
        return self.conn.execute("SELECT 1 FROM inbox_unfolded WHERE message_id=?",
                                 (message_id,)).fetchone() is None

    def message_answer_complete(self, message_id: int) -> bool:
        """Whether message ``message_id`` was sent as all of the person's answer."""
        return self.conn.execute("SELECT 1 FROM inbox_answer_complete WHERE message_id=?",
                                 (message_id,)).fetchone() is not None

    def message_worker(self, message_id: int) -> tuple[str, str, float] | None:
        """If ``message_id`` is a worker's report, or carries it: that worker's profile, branch
        and seconds from its start to the report (recorded by ``enqueue``, ``outbox_deliver``)."""
        row = self.conn.execute("SELECT profile, branch, seconds FROM inbox_workers WHERE message_id=?",
                                (message_id,)).fetchone()
        return (row["profile"], row["branch"], row["seconds"]) if row else None

    def get_message(self, agent_id: str, message_id: int) -> Message | None:
        row = self.conn.execute(
            "SELECT * FROM inbox WHERE id=? AND agent_id=?", (message_id, agent_id)
        ).fetchone()
        return _load(Message, row) if row else None

    def review_messages(self, agent_id: str, supervisor_ids: list[str]) -> list[Message]:
        """This worker's current and authenticated former supervisor updates.

        Include delivered and queued updates; delivery notices carry no spec.
        Handover marks only existing messages from the departing supervisor
        to its descendants, retaining their original sender and recipient.
        An empty current ancestry still admits those marked rows, never an
        unrelated sender's messages or later messages from a former supervisor.
        """
        placeholders = ",".join("?" for _ in supervisor_ids) or "NULL"
        rows = self.conn.execute(
            "SELECT * FROM inbox WHERE agent_id=? "
            f"AND (supervisor_context=1 OR sender_id IN ({placeholders})) "
            "AND (held=1 OR noticed_at IS NULL) ORDER BY id",
            (agent_id, *supervisor_ids),
        )
        return [_load(Message, row) for row in rows]

    def unread(self, agent_id: str) -> list[Message]:
        rows = self.conn.execute(
            "SELECT * FROM inbox WHERE agent_id=? AND held=1 AND delivered_at IS NULL ORDER BY id",
            (agent_id,),
        )
        return [_load(Message, r) for r in rows]

    def unread_count(self, agent_id: str) -> int:
        row = self.conn.execute(
            "SELECT COUNT(*) FROM inbox WHERE agent_id=? AND held=1 AND delivered_at IS NULL",
            (agent_id,),
        ).fetchone()
        return int(row[0])

    def outstanding(self, agent_id: str, text: str) -> bool:
        """Whether a message containing ``text`` is still queued for the agent
        or held unread."""
        row = self.conn.execute(
            "SELECT 1 FROM inbox WHERE agent_id=? AND delivered_at IS NULL AND instr(body, ?) > 0 LIMIT 1",
            (agent_id, text),
        ).fetchone()
        return row is not None

    NOTICE_TTL = 120.0  # seconds a notice counts as outstanding before another may go

    def claim_notice(self, agent_id: str, *, require_queued: bool = False) -> list[Message] | None:
        """The unread messages a new notice should cover, marking them noticed;
        None when there are none, or a notice went out within ``NOTICE_TTL``
        (one covers everything unread, so a later message adds no second one;
        after that a lost notice is sent again). With require_queued, a claim
        interrupted before its outgoing row was saved doesn't count."""
        with (nullcontext(self.conn) if self.conn.in_transaction else self.tx()) as c:
            rows = c.execute(
                "SELECT * FROM inbox WHERE agent_id=? AND held=1 AND delivered_at IS NULL ORDER BY id",
                (agent_id,),
            ).fetchall()
            if not rows:
                return None
            last = max((r["noticed_at"] or 0.0) for r in rows)
            if last and time.time() - last < self.NOTICE_TTL:
                # A previous batch can have the same timestamp. Its notice
                # predates the held rows covered by this claim.
                if not require_queued or c.execute(
                    "SELECT 1 FROM inbox WHERE agent_id=? AND id>? AND COALESCE(held,0)=0"
                    " AND noticed_at>=? LIMIT 1",
                    (agent_id, max(r["id"] for r in rows if r["noticed_at"] == last), last),
                ).fetchone():
                    return None
            c.execute(
                "UPDATE inbox SET noticed_at=? WHERE agent_id=? AND held=1 AND delivered_at IS NULL",
                (time.time(), agent_id),
            )
            return [_load(Message, r) for r in rows]

    def claim_stop_reminder(self, agent_id: str, repeat: bool = False) -> list[Message] | None:
        """The unread messages a Stop should remind the agent of, marking the
        reminder sent; None when there are none, or (unless ``repeat``) a Stop
        reminded it of this unread batch within ``NOTICE_TTL`` (read_held ends
        the batch). Separate from claim_notice: a notice that went out when
        the message arrived may have been lost, and the stop is the last chance
        to hand it over before the agent sits idle."""
        with (nullcontext(self.conn) if self.conn.in_transaction else self.tx()) as c:
            rows = c.execute(
                "SELECT * FROM inbox WHERE agent_id=? AND held=1 AND delivered_at IS NULL ORDER BY id",
                (agent_id,),
            ).fetchall()
            last = c.execute("SELECT stop_reminded_at FROM agents WHERE id=?",
                             (agent_id,)).fetchone()
            if not rows or (not repeat and last and last[0] and time.time() - last[0] < self.NOTICE_TTL):
                return None
            c.execute("UPDATE agents SET stop_reminded_at=? WHERE id=?", (time.time(), agent_id))
            return [_load(Message, r) for r in rows]

    def reset_notice(self, agent_id: str) -> None:
        """Release a failed notice's claim unless its queued copy still owns it.

        A transport denial can leave the notice pending. Keep its claim so a
        later notification cannot duplicate it before flush delivers that row.
        """
        with self.tx() as c:
            c.execute(
                "UPDATE inbox SET noticed_at=NULL WHERE agent_id=? AND held=1 AND delivered_at IS NULL"
                " AND NOT EXISTS (SELECT 1 FROM inbox WHERE agent_id=? AND COALESCE(held,0)=0"
                " AND noticed_at IS NOT NULL AND delivered_at IS NULL)",
                (agent_id, agent_id),
            )

    def read_held(self, agent_id: str) -> list[Message]:
        """Every unread held message, and every message still queued to be
        pushed (the person's, say) but the one a pane delivery is typing,
        marked read: whichever path runs first delivers each once. A Stop's
        reminder covered only the held ones (claim_stop_reminder): mail after
        them gets its own. Nothing while a quota switch is moving the session:
        a supervisor about to stop must not take what its successor should get."""
        with self.tx() as c:
            if self.quota_switching(agent_id):
                return []
            typing = _pane_delivery_message(c, agent_id)
            rows = c.execute(
                "SELECT * FROM inbox WHERE agent_id=? AND delivered_at IS NULL AND (held=1 OR "
                "(COALESCE(held,0)=0 AND noticed_at IS NULL AND id IS NOT ?)) ORDER BY id",
                (agent_id, typing),
            ).fetchall()
            now = time.time()
            c.executemany("UPDATE inbox SET delivered_at=? WHERE id=?", [(now, r["id"]) for r in rows])
            c.execute("UPDATE agents SET stop_reminded_at=NULL WHERE id=?", (agent_id,))
            # A notice still queued announces only what was just read: it would wake the agent for nothing.
            c.execute("DELETE FROM inbox WHERE agent_id=? AND COALESCE(held,0)=0 "
                      "AND delivered_at IS NULL AND noticed_at IS NOT NULL", (agent_id,))
            if _pane_delivery_message(c, agent_id) is None:
                # Its message is gone (a notice just dropped, typed as far as
                # its lead): nothing is left to resume, and the queue moves on.
                # In Codex what was typed is still in the composer, and only the
                # mark says it is brindle's to take out (agents._erase_retired).
                # Without its message the mark holds nothing back meanwhile.
                saved = c.execute("SELECT value FROM agent_marks WHERE agent_id=? AND kind='pane-delivery'",
                                  (agent_id,)).fetchone()
                state = json.loads(saved["value"]) if saved else {}
                if state.get("provider") != "codex" or not self._pane_written(state):
                    c.execute("DELETE FROM agent_marks WHERE agent_id=? AND kind='pane-delivery'", (agent_id,))
            return [_load(Message, r) for r in rows]

    def message_delivered(self, message_id: int) -> bool:
        """Whether the specific message ``enqueue`` returned has since been
        delivered (by ``pop_pending`` or a reconcile-triggered flush)."""
        row = self.conn.execute(
            "SELECT delivered_at FROM inbox WHERE id=?", (message_id,)
        ).fetchone()
        return bool(row and row[0] is not None)

    # -- autopilot -----------------------------------------------------------

    def get_autopilot(self, root_id: str) -> Autopilot | None:
        row = self.conn.execute("SELECT * FROM autopilot WHERE root_id=?", (root_id,)).fetchone()
        if row is None:
            # Live sessions created before goal driving became unconditional
            # may have no row. Backfill at lookup so hooks and continuation agree.
            root = self.get_agent(root_id)
            if root and root.parent_id is None and root.mode == "interactive" \
                    and root.status not in ("paused", "done"):
                self.writer.conn.execute(
                    "INSERT OR IGNORE INTO autopilot (root_id, enabled, created_at) "
                    "SELECT id, 1, ? FROM agents WHERE id=? AND parent_id IS NULL "
                    "AND mode='interactive' AND status NOT IN ('paused', 'done')",
                    (time.time(), root_id),
                )
                row = self.conn.execute("SELECT * FROM autopilot WHERE root_id=?", (root_id,)).fetchone()
        ap = _load(Autopilot, row) if row else None
        if ap:
            ap.enabled = 1  # Legacy off values no longer disable the goal driver.
            request = self.conn.execute("SELECT offer, goal_at FROM goal_doc_requests WHERE root_id=?",
                                        (root_id,)).fetchone()
            ap.plan_offer = request["offer"] if request else None
            ap.offer_goal_at = request["goal_at"] if request else None
            summary = self.conn.execute("SELECT summary FROM goal_summaries WHERE root_id=?", (root_id,)).fetchone()
            ap.summary = summary["summary"] if summary else None
        return ap

    def legacy_goal_owners(self) -> list[str]:
        """Sessions whose goal was loaded from a shared goals.md before each
        session had its own file (``goals_file`` set), newest first."""
        rows = self.conn.execute(
            "SELECT root_id FROM autopilot WHERE goals_file IS NOT NULL ORDER BY created_at DESC")
        return [r["root_id"] for r in rows]

    def add_autopilot(self, root_id: str, enabled: bool = True) -> None:
        with self.tx() as c:
            c.execute(
                "INSERT OR IGNORE INTO autopilot (root_id, enabled, created_at) VALUES (?,?,?)",
                (root_id, int(enabled), time.time()),
            )

    def remember_inbox_question_time(self, root_id: str) -> None:
        """Keep the original time of the current question, including across reminders."""
        self.conn.execute(
            "INSERT INTO inbox_question_times (root_id, generation, asked_at) "
            "SELECT ap.root_id, COALESCE(o.generation, 0), ap.nudged_time FROM autopilot ap "
            "LEFT JOIN inbox_occurrences o ON o.source='question:' || ap.root_id "
            "WHERE ap.root_id=? AND ap.state='blocked' AND ap.question=ap.note AND ap.nudged_time>0 "
            "ON CONFLICT(root_id) DO UPDATE SET generation=excluded.generation, asked_at=excluded.asked_at "
            "WHERE inbox_question_times.generation<>excluded.generation", (root_id,),
        )

    def preserve_pruned_question_times(self, cutoff: float) -> None:
        """Backfill already-reminded questions from their last ask before its event is pruned."""
        self.conn.execute(
            "INSERT INTO inbox_question_times (root_id, generation, asked_at) "
            "SELECT ap.root_id, COALESCE(o.generation, 0), e.ts FROM autopilot ap "
            "LEFT JOIN inbox_occurrences o ON o.source='question:' || ap.root_id "
            "LEFT JOIN inbox_question_times t ON t.root_id=ap.root_id AND t.generation=COALESCE(o.generation, 0) "
            "JOIN events e ON e.id=(SELECT id FROM events WHERE agent_id=ap.root_id "
            "AND kind='autopilot.need_user' ORDER BY id DESC LIMIT 1) "
            "WHERE ap.state='blocked' AND ap.question=ap.note AND ap.nudged_time<0 AND t.root_id IS NULL "
            "AND e.ts<? AND json_extract(e.payload, '$.ask') AND json_extract(e.payload, '$.question')=ap.question "
            "ON CONFLICT(root_id) DO UPDATE SET generation=excluded.generation, asked_at=excluded.asked_at",
            (cutoff,),
        )

    def update_autopilot(self, root_id: str, **fields: object) -> None:
        """Update goal fields, joining a caller's goal-replacement transaction."""
        has_summary = "summary" in fields
        summary = fields.pop("summary", None)
        offer = fields.pop("plan_offer", "keep")
        goal_at = fields.pop("offer_goal_at", None)
        update_asker = "question" in fields or "question_asked_by" in fields
        asked_by = fields.pop("question_asked_by", None)
        question_fields = {k: fields[k] for k in fields.keys() & {"state", "note", "question"}}
        if update_asker:
            question_fields["asked_by"] = asked_by
        with (nullcontext(self.conn) if self.conn.in_transaction else self.tx()) as c:
            nudged_time = fields.get("nudged_time")
            if isinstance(nudged_time, (int, float)) and nudged_time < 0:
                self.remember_inbox_question_time(root_id)
            if question_fields:
                before = c.execute("SELECT ap.state, ap.note, ap.question, asker.asked_by FROM autopilot ap "
                                   "LEFT JOIN inbox_question_askers asker ON asker.root_id=ap.root_id "
                                   "WHERE ap.root_id=?", (root_id,)).fetchone()
                if before and before["state"] != "done" and fields.get("state") == "done":
                    fields["external_wait"] = None
                    c.execute("INSERT OR IGNORE INTO agent_marks (agent_id, kind, value) VALUES (?,?,?)",
                              (root_id, GOAL_REACHED_MARK, repr(time.time())))
                if before and any(value != before[key] for key, value in question_fields.items()):
                    c.execute("INSERT INTO inbox_occurrences (source, generation) VALUES (?,1) "
                              "ON CONFLICT(source) DO UPDATE SET generation=generation+1", (f"question:{root_id}",))
                    if update_asker and asked_by != before["asked_by"]:
                        if asked_by is None:
                            c.execute("DELETE FROM inbox_question_askers WHERE root_id=?", (root_id,))
                        else:
                            c.execute("INSERT INTO inbox_question_askers (root_id, asked_by) VALUES (?,?) "
                                      "ON CONFLICT(root_id) DO UPDATE SET asked_by=excluded.asked_by", (root_id, asked_by))
            if has_summary:
                if summary is None:
                    c.execute("DELETE FROM goal_summaries WHERE root_id=?", (root_id,))
                else:
                    c.execute("INSERT INTO goal_summaries (root_id, summary) VALUES (?,?) "
                              "ON CONFLICT(root_id) DO UPDATE SET summary=excluded.summary", (root_id, summary))
            if fields:
                cols = ", ".join(f"{k}=?" for k in fields)
                c.execute(f"UPDATE autopilot SET {cols} WHERE root_id=?", (*fields.values(), root_id))
            if "external_wait" in fields:
                ext = fields["external_wait"]
                if ext is None:
                    c.execute("DELETE FROM agent_waits WHERE agent_id=? AND kind='declared'", (root_id,))
                    c.execute("DELETE FROM agent_marks WHERE agent_id=? AND kind=?", (root_id, DECLARED_WAIT_MARK))
                elif isinstance(ext, str):
                    try:
                        w = json.loads(ext)
                        desc = (w.get("note") or "").strip()[:500] or "outside job"
                        now_ts = time.time()
                        mark_payload = json.dumps({
                            "description": desc,
                            "command": (w.get("note") or "").strip()[:500] or None,
                            "pid": w.get("pid"),
                            "until": w.get("until"),
                            "path": w.get("path"),
                            "since": now_ts,
                            "alerted_at": None,
                        })
                        c.execute(
                            "INSERT OR REPLACE INTO agent_marks (agent_id, kind, value) VALUES (?, ?, ?)",
                            (root_id, DECLARED_WAIT_MARK, mark_payload),
                        )
                        cur_wait = c.execute("SELECT kind FROM agent_waits WHERE agent_id=?", (root_id,)).fetchone()
                        if cur_wait is None or cur_wait["kind"] == "declared":
                            c.execute(
                                "INSERT OR REPLACE INTO agent_waits "
                                "(agent_id, kind, description, pid, until_ts, path, since, last_progress_at, last_output_at) "
                                "VALUES (?, 'declared', ?, ?, ?, ?, ?, ?, ?)",
                                (root_id, desc, w.get("pid"), w.get("until"), w.get("path"), now_ts, now_ts, now_ts),
                            )
                    except (ValueError, TypeError):
                        pass
            if offer != "keep":
                c.execute("INSERT INTO goal_doc_requests (root_id, requested, offer) VALUES (?,0,?) "
                          "ON CONFLICT(root_id) DO UPDATE SET offer=excluded.offer", (root_id, offer))
            if goal_at is not None:
                c.execute("INSERT INTO goal_doc_requests (root_id, requested, goal_at) VALUES (?,0,?) "
                          "ON CONFLICT(root_id) DO UPDATE SET goal_at=excluded.goal_at", (root_id, goal_at))
        if "proposal" in fields:
            # Both the app and the terminal can settle proposed checks.
            bus.publish_agent(self, "checks.changed", root_id)

    def open_plan_offer(self, root_id: str, goal: str, offer: str) -> bool:
        """Open ``offer`` (to plan the goal first) only if ``goal`` is still the
        session's goal and it has never been offered or answered: one atomic
        write, so a delayed evaluation cannot overwrite an answer or a newer
        goal's state. (``requested`` is a column of the retired doc request.)"""
        with self.tx() as c:
            row = c.execute("SELECT goal FROM autopilot WHERE root_id=?", (root_id,)).fetchone()
            if row is None or row["goal"] != goal:
                return False
            c.execute("INSERT OR IGNORE INTO goal_doc_requests (root_id, requested) VALUES (?,0)", (root_id,))
            return c.execute("UPDATE goal_doc_requests SET offer=? WHERE root_id=? AND offer IS NULL",
                             (offer, root_id)).rowcount == 1

    def set_external_wait(self, root_id: str, wait: str, now: float | None = None) -> None:
        """A repeated declaration must leave the existing wait intact."""
        now = time.time() if now is None else now
        try:
            data = json.loads(wait)
        except (ValueError, TypeError):
            data = {}
        self.set_declared_wait(
            root_id,
            note=data.get("note") or "",
            pid=data.get("pid"),
            until=data.get("until"),
            path=data.get("path"),
            raw_json=wait,
            now=now,
        )

    def finish_external_wait(self, root_id: str, wait: str, now: float, message: str) -> bool:
        """Atomically replace a wait with its durable completion notice."""
        with self.tx() as c:
            w_row = c.execute("SELECT since FROM agent_waits WHERE agent_id=? AND kind='declared'",
                              (root_id,)).fetchone()
            m_row = c.execute("SELECT value FROM agent_marks WHERE agent_id=? AND kind=?",
                              (root_id, DECLARED_WAIT_MARK)).fetchone()
            changed = c.execute(
                "UPDATE autopilot SET external_wait=NULL, nudges=0, nudged_at=progress, nudged_time=? "
                "WHERE root_id=? AND external_wait=?", (now, root_id, wait)).rowcount
            if changed:
                c.execute("DELETE FROM agent_waits WHERE agent_id=? AND kind='declared'", (root_id,))
                c.execute("DELETE FROM agent_marks WHERE agent_id=? AND kind=?", (root_id, DECLARED_WAIT_MARK))
                since = float(w_row["since"]) if w_row is not None else None
                if since is None and m_row is not None:
                    try:
                        since = float(json.loads(m_row["value"]).get("since", now))
                    except (ValueError, TypeError):
                        since = None
                if since is not None:
                    self._record_wait_spell_tx(c, root_id, max(0.0, now - since), now)
                c.execute("INSERT INTO inbox (agent_id, sender_id, body, created_at) VALUES (?,NULL,?,?)",
                          (root_id, mask(message), now))
            return bool(changed)

    # -- per-agent waits & wait metrics --------------------------------------

    @staticmethod
    def _row_to_agent_wait(row: sqlite3.Row) -> AgentWait:
        keys = set(row.keys())
        try:
            t_ids = json.loads(row["task_ids"]) if "task_ids" in keys and row["task_ids"] else []
        except (ValueError, TypeError):
            t_ids = []
        try:
            t_types = json.loads(row["task_types"]) if "task_types" in keys and row["task_types"] else []
        except (ValueError, TypeError):
            t_types = []
        since = float(row["since"])
        last_prog = float(row["last_progress_at"]) if "last_progress_at" in keys and row["last_progress_at"] is not None else since
        last_out = float(row["last_output_at"]) if "last_output_at" in keys and row["last_output_at"] is not None else since
        return AgentWait(
            agent_id=row["agent_id"],
            kind=row["kind"],
            description=row["description"],
            since=since,
            command=row["command"] if "command" in keys else None,
            task_ids=[str(x) for x in t_ids],
            task_types=[str(x) for x in t_types],
            output_path=row["output_path"] if "output_path" in keys else None,
            pid=int(row["pid"]) if "pid" in keys and row["pid"] is not None else None,
            until=float(row["until_ts"]) if "until_ts" in keys and row["until_ts"] is not None else None,
            path=row["path"] if "path" in keys else None,
            last_cpu=float(row["last_cpu"]) if "last_cpu" in keys and row["last_cpu"] is not None else None,
            last_size=int(row["last_size"]) if "last_size" in keys and row["last_size"] is not None else None,
            last_mtime=float(row["last_mtime"]) if "last_mtime" in keys and row["last_mtime"] is not None else None,
            last_progress_at=last_prog,
            last_output_at=last_out,
            exited_at=float(row["exited_at"]) if "exited_at" in keys and row["exited_at"] is not None else None,
            checked_at=float(row["checked_at"]) if "checked_at" in keys and row["checked_at"] is not None else None,
            alerted_at=float(row["alerted_at"]) if "alerted_at" in keys and row["alerted_at"] is not None else None,
            job_id=row["job_id"] if "job_id" in keys else None,
        )

    @staticmethod
    def _mark_to_declared_wait(agent_id: str, raw_value: str) -> AgentWait | None:
        try:
            w = json.loads(raw_value)
            since = float(w.get("since") or time.time())
            desc = (w.get("description") or w.get("note") or "").strip()[:500] or "outside job"
            return AgentWait(
                agent_id=agent_id,
                kind="declared",
                description=desc,
                since=since,
                command=w.get("command"),
                pid=int(w["pid"]) if w.get("pid") is not None else None,
                until=float(w["until"]) if w.get("until") is not None else None,
                path=w.get("path"),
                last_progress_at=since,
                last_output_at=since,
                alerted_at=float(w["alerted_at"]) if w.get("alerted_at") is not None else None,
            )
        except (ValueError, TypeError):
            return None

    def _declared_wait_fallback(self, c: sqlite3.Connection, agent_id: str) -> AgentWait | None:
        mark_row = c.execute(
            "SELECT value FROM agent_marks WHERE agent_id=? AND kind=?",
            (agent_id, DECLARED_WAIT_MARK),
        ).fetchone()
        if mark_row is not None:
            parsed = self._mark_to_declared_wait(agent_id, mark_row["value"])
            if parsed is not None:
                return parsed
        ap_row = c.execute("SELECT external_wait, created_at FROM autopilot WHERE root_id=?",
                           (agent_id,)).fetchone()
        if ap_row and ap_row["external_wait"]:
            try:
                w = json.loads(ap_row["external_wait"])
                desc = (w.get("note") or "").strip()[:500] or "outside job"
                since = float(ap_row["created_at"] or time.time())
                return AgentWait(
                    agent_id=agent_id,
                    kind="declared",
                    description=desc,
                    since=since,
                    pid=w.get("pid"),
                    until=w.get("until"),
                    path=w.get("path"),
                    last_progress_at=since,
                    last_output_at=since,
                )
            except (ValueError, TypeError):
                return None
        return None

    def get_agent_wait(self, agent_id: str, kind: str | None = None) -> AgentWait | None:
        """Return a specific wait or the agent's primary wait from ``agent_waits``."""
        row = self.conn.execute(
            "SELECT * FROM agent_waits WHERE agent_id=? AND (? IS NULL OR kind=?)",
            (agent_id, kind, kind),
        ).fetchone()
        if row is not None:
            return self._row_to_agent_wait(row)
        if kind not in (None, "declared"):
            return None
        return self._declared_wait_fallback(self.conn, agent_id)

    def list_agent_waits(self) -> list[AgentWait]:
        rows = self.conn.execute("SELECT * FROM agent_waits ORDER BY since ASC").fetchall()
        waits = [self._row_to_agent_wait(r) for r in rows]
        declared_agents = {w.agent_id for w in waits if w.kind == "declared"}
        for m_row in self.conn.execute(
            "SELECT agent_id, value FROM agent_marks WHERE kind=?",
            (DECLARED_WAIT_MARK,),
        ).fetchall():
            if m_row["agent_id"] not in declared_agents:
                extra = self._mark_to_declared_wait(m_row["agent_id"], m_row["value"])
                if extra is not None:
                    waits.append(extra)
        waits.sort(key=lambda w: w.since)
        return waits

    @staticmethod
    def _resolve_valid_job_link_tx(
        c: sqlite3.Connection,
        agent_id: str,
        job_id: str | None,
    ) -> str | None:
        if job_id is None or not str(job_id).strip():
            return None
        row = c.execute(
            "SELECT j.id FROM jobs j JOIN agents a ON a.id=? "
            "WHERE j.id=? AND j.owner_agent_id=a.id AND j.workspace_id IS a.workspace_id",
            (agent_id, str(job_id)),
        ).fetchone()
        return str(row["id"]) if row is not None else None

    def register_job_wait(self, agent_id: str, job_id: str, now: float | None = None):
        """Read the job and elect to wait under the same write transaction."""
        now = time.time() if now is None else now
        with self.tx() as c:
            owned_id = self._resolve_valid_job_link_tx(c, agent_id, job_id)
            if owned_id is None:
                raise ValueError(f"No job {job_id!r} owned by agent {agent_id!r}")
            job = self.get_job(owned_id)
            if job.is_terminal:
                return job, None
            existing = self.get_agent_wait(agent_id)
            if existing is not None:
                if existing.kind == "job" and existing.job_id == job.id:
                    return job, existing
                raise ValueError(f"Agent {agent_id!r} already has an active {existing.kind} wait")
            description = job.command_display.strip()[:500] or f"job {job.id}"
            row = c.execute(
                "INSERT INTO agent_waits "
                "(agent_id, kind, job_id, description, since, last_progress_at, last_output_at) "
                "VALUES (?, 'job', ?, ?, ?, ?, ?) RETURNING *",
                (agent_id, job.id, description, now, now, now),
            ).fetchone()
            return job, self._row_to_agent_wait(row)

    def finish_job_wait(self, job_id: str, message_head: str, now: float | None = None) -> bool:
        """Clear the matching terminal job wait and durably queue its wake-up."""
        now = time.time() if now is None else now
        with (nullcontext(self.conn) if self.conn.in_transaction else self.tx()) as c:
            job = self.get_job(job_id)
            if job is None or not job.is_terminal:
                return False
            agent_id = job.owner_agent_id
            row = c.execute(
                "DELETE FROM agent_waits WHERE agent_id=? AND kind='job' AND job_id=? "
                "RETURNING since, description",
                (agent_id, job.id),
            ).fetchone()
            if row is None:
                return False
            self._record_wait_spell_tx(c, agent_id, now - row["since"], now)
            self._restore_declared_wait_tx(c, agent_id)
            moved = c.execute(
                "UPDATE agents SET status='idle', status_since=? WHERE id=? AND status='waiting' "
                "AND NOT EXISTS (SELECT 1 FROM agent_waits WHERE agent_id=agents.id) "
                "AND NOT EXISTS (SELECT 1 FROM permission_requests WHERE agent_id=agents.id "
                "AND channel IN ('hook', 'supervisor'))",
                (now, agent_id),
            ).rowcount
            outcome = job.lifecycle
            if job.exit_code is not None:
                outcome += f", exit code {job.exit_code}"
            message = f"{message_head}: {row['description']} ({outcome}). Continue with the next step."
            # The job outlives a switch that moved its owner's session.
            c.execute("INSERT INTO inbox (agent_id, sender_id, body, created_at) VALUES (?,NULL,?,?)",
                      (self.live_recipient(agent_id), mask(message), now))
        if moved:
            bus.publish_agent(self, "agent.status", agent_id, status="idle")
        return True

    def stop_for_agent_wait(self, agent_id: str, *, allow_legacy: bool) -> bool:
        """Set Stop's status using the current wait and inbox in one transaction."""
        with self.tx() as c:
            row = c.execute("SELECT status FROM agents WHERE id=?", (agent_id,)).fetchone()
            if row is None:
                return False
            wait = self.get_agent_wait(agent_id)
            if wait is not None and wait.kind != "job" and not allow_legacy:
                return False
            pending = self.pending_count(agent_id)
            if wait is None and not pending:
                return False
            status = "idle" if pending else "waiting"
            c.execute(f"UPDATE agents SET {self._STAMP}, status=?, stop_blocked=0 WHERE id=?",
                      (status, time.time(), status, agent_id))
        if row["status"] != status:
            bus.publish_agent(self, "agent.status", agent_id, status=status)
        return True

    def set_background_wait(
        self,
        agent_id: str,
        description: str,
        command: str | None = None,
        task_ids: list[str] | tuple[str, ...] = (),
        task_types: list[str] | tuple[str, ...] = (),
        output_path: str | None = None,
        pid: int | None = None,
        job_id: str | None = None,
        now: float | None = None,
    ) -> AgentWait:
        now = time.time() if now is None else now
        desc = (description or command or "background task").strip()[:500]
        ids_json = json.dumps([str(x) for x in task_ids])
        types_json = json.dumps([str(x) for x in task_types])
        with self.tx() as c:
            existing = c.execute("SELECT * FROM agent_waits WHERE agent_id=?", (agent_id,)).fetchone()
            if existing is not None and existing["kind"] == "job":
                return self._row_to_agent_wait(existing)
            valid_job_id = self._resolve_valid_job_link_tx(c, agent_id, job_id)
            if existing is not None and existing["kind"] == "background":
                out_path = output_path if output_path is not None else existing["output_path"]
                # The saved PID is only attributable when both snapshots
                # identify the same single task.
                same_task = len(task_ids) == len(task_types) == 1 and (
                    existing["task_ids"] == ids_json and existing["task_types"] == types_json
                )
                use_pid = existing["pid"] if pid is None and same_task else pid
                use_job = (
                    valid_job_id
                    if job_id is not None
                    else self._resolve_valid_job_link_tx(c, agent_id, existing["job_id"])
                )
                c.execute(
                    "UPDATE agent_waits SET description=?, command=?, task_ids=?, task_types=?, "
                    "output_path=?, pid=?, job_id=? WHERE agent_id=?",
                    (desc, command if command is not None else existing["command"],
                     ids_json, types_json, out_path, use_pid, use_job, agent_id),
                )
            else:
                # A task still running from a wait the agent's next step ended is one wait with
                # it: its start and its alert carry over. Other tasks start their own.
                since, alerted_at = now, None
                ended = self._take_ended_wait_tx(c, agent_id)
                if ended is not None:
                    if {str(x) for x in task_ids} & set(ended["task_ids"]):
                        since, alerted_at = ended["since"], ended["alerted_at"]
                    else:
                        self._record_wait_spell_tx(c, agent_id, ended["ended"] - ended["since"], now)
                c.execute(
                    "INSERT OR REPLACE INTO agent_waits "
                    "(agent_id, kind, description, command, task_ids, task_types, output_path, pid, "
                    "since, last_progress_at, last_output_at, job_id, alerted_at) "
                    "VALUES (?, 'background', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (agent_id, desc, command, ids_json, types_json, output_path, pid, since, now, now,
                     valid_job_id, alerted_at),
                )
            row = c.execute("SELECT * FROM agent_waits WHERE agent_id=?", (agent_id,)).fetchone()
        return self._row_to_agent_wait(row)

    def set_declared_wait(
        self,
        agent_id: str,
        note: str = "",
        pid: int | None = None,
        until: float | None = None,
        path: str | None = None,
        raw_json: str | None = None,
        now: float | None = None,
    ) -> bool:
        """Record a declared wait_on for ``agent_id``. A repeated declaration
        while a wait is already active leaves the existing wait intact.
        A session whose goal is done cannot declare a wait."""
        now = time.time() if now is None else now
        clean_note = (note or "").strip()[:500]
        parts = []
        if pid:
            parts.append(f"pid {pid}")
        if path:
            parts.append(f"file {path}")
        if until is not None:
            try:
                deadline = time.strftime("%H:%M UTC", time.gmtime(until))
            except (OverflowError, OSError, ValueError):
                deadline = f"{until:g} Unix time"
            parts.append(f"until {deadline}")
        desc = clean_note or ", ".join(parts) or "outside job"
        ext_json = raw_json or json.dumps({"pid": pid, "until": until, "path": path or None, "note": clean_note})
        mark_json = json.dumps({
            "description": desc,
            "command": clean_note or None,
            "pid": pid,
            "until": until,
            "path": path or None,
            "since": now,
            "alerted_at": None,
        })
        with self.tx() as c:
            ap = c.execute("SELECT state, external_wait FROM autopilot WHERE root_id=?", (agent_id,)).fetchone()
            if ap is not None and ap["state"] == "done":
                return False
            existing = c.execute("SELECT kind FROM agent_waits WHERE agent_id=?", (agent_id,)).fetchone()
            existing_mark = c.execute(
                "SELECT 1 FROM agent_marks WHERE agent_id=? AND kind=?",
                (agent_id, DECLARED_WAIT_MARK),
            ).fetchone()
            if (
                (ap is not None and ap["external_wait"] is not None)
                or (existing is not None and existing["kind"] in ("declared", "job"))
                or existing_mark is not None
            ):
                return False
            if ap is not None:
                c.execute("UPDATE autopilot SET external_wait=? WHERE root_id=? AND external_wait IS NULL",
                          (ext_json, agent_id))
            c.execute(
                "INSERT OR REPLACE INTO agent_marks (agent_id, kind, value) VALUES (?, ?, ?)",
                (agent_id, DECLARED_WAIT_MARK, mark_json),
            )
            if existing is None:
                c.execute(
                    "INSERT INTO agent_waits "
                    "(agent_id, kind, description, command, pid, until_ts, path, since, "
                    "last_progress_at, last_output_at, job_id) "
                    "VALUES (?, 'declared', ?, ?, ?, ?, ?, ?, ?, ?, NULL)",
                    (agent_id, desc, clean_note or None, pid, until, path or None, now, now, now),
                )
            return True

    def mark_wait_alerted(self, wait: AgentWait, now: float | None = None) -> bool:
        now = time.time() if now is None else now
        with self.tx() as c:
            return c.execute(
                "UPDATE agent_waits SET alerted_at=? WHERE agent_id=? AND kind=? AND since=? AND alerted_at IS NULL",
                (now, wait.agent_id, wait.kind, wait.since),
            ).rowcount == 1

    def _restore_declared_wait_tx(self, c: sqlite3.Connection, agent_id: str) -> None:
        if c.execute("SELECT 1 FROM agent_waits WHERE agent_id=?", (agent_id,)).fetchone() is not None:
            return
        declared = self._declared_wait_fallback(c, agent_id)
        if declared is None:
            return
        c.execute(
            "INSERT INTO agent_waits "
            "(agent_id, kind, description, command, pid, until_ts, path, since, "
            "last_progress_at, last_output_at, alerted_at, job_id) "
            "VALUES (?, 'declared', ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL)",
            (
                agent_id, declared.description, declared.command, declared.pid,
                declared.until, declared.path, declared.since,
                declared.last_progress_at or declared.since,
                declared.last_output_at or declared.since,
                declared.alerted_at,
            ),
        )

    def rearm_agent_waits(self, now: float | None = None, agent_id: str | None = None) -> None:
        """Count the waits that began before a restart (of the daemon, or of
        ``agent_id``'s process) from ``now``: the time before it wasn't spent
        waiting. A job wait keeps its start: the job outlives both."""
        now = time.time() if now is None else now
        with self.tx() as c:
            c.execute(
                "UPDATE agent_waits SET since=? WHERE since<? AND kind!='job' AND (? IS NULL OR agent_id=?)",
                (now, now, agent_id, agent_id),
            )
            marks = c.execute(
                "SELECT agent_id, kind, value FROM agent_marks WHERE kind IN (?, ?) AND (? IS NULL OR agent_id=?)",
                (DECLARED_WAIT_MARK, ENDED_WAIT_MARK, agent_id, agent_id),
            ).fetchall()
            for mark in marks:   # waits to be restored from a mark count from now too
                try:
                    value = json.loads(mark["value"])
                    if float(value["since"]) >= now:
                        continue
                except (ValueError, TypeError, KeyError):
                    continue
                c.execute("UPDATE agent_marks SET value=? WHERE agent_id=? AND kind=?",
                          (json.dumps({**value, "since": now}), mark["agent_id"], mark["kind"]))

    def _take_ended_wait_tx(self, c: sqlite3.Connection, agent_id: str) -> dict | None:
        row = c.execute("SELECT value FROM agent_marks WHERE agent_id=? AND kind=?",
                        (agent_id, ENDED_WAIT_MARK)).fetchone()
        if row is None:
            return None
        c.execute("DELETE FROM agent_marks WHERE agent_id=? AND kind=?", (agent_id, ENDED_WAIT_MARK))
        return json.loads(row["value"])

    def end_background_wait(self, agent_id: str, now: float | None = None) -> None:
        """End the background wait of an agent taking its next step, keeping it
        aside: a Stop that records one of its tasks again carries it on
        (set_background_wait), and clear_agent_wait finishes it."""
        now = time.time() if now is None else now
        with self.tx() as c:
            row = c.execute("SELECT * FROM agent_waits WHERE agent_id=? AND kind='background'",
                            (agent_id,)).fetchone()
            if row is None:
                return
            wait = self._row_to_agent_wait(row)
            c.execute("DELETE FROM agent_waits WHERE agent_id=?", (agent_id,))
            c.execute(
                "INSERT OR REPLACE INTO agent_marks (agent_id, kind, value) VALUES (?, ?, ?)",
                (agent_id, ENDED_WAIT_MARK, json.dumps({
                    "task_ids": wait.task_ids, "since": wait.since, "ended": now, "alerted_at": wait.alerted_at,
                })),
            )
            self._restore_declared_wait_tx(c, agent_id)

    def clear_agent_wait(
        self,
        agent_id: str,
        kind: str | None = None,
        now: float | None = None,
        record_spell: bool = True,
        pid: int | None = None,
        *,
        since: float | None = None,
        relaunch_notice: str | None = None,
        background_session_ref: str | None = None,
    ) -> AgentWait | None:
        """Clear a matching wait and atomically save its relaunch notice, if supplied."""
        now = time.time() if now is None else now
        with self.tx() as c:
            if background_session_ref is not None and c.execute(
                "SELECT 1 FROM agents WHERE id=? AND session_ref=?",
                (agent_id, background_session_ref),
            ).fetchone() is None:
                return None
            row = c.execute(
                "SELECT * FROM agent_waits WHERE agent_id=? AND (? IS NULL OR kind=?)",
                (agent_id, kind, kind),
            ).fetchone()
            if pid is not None and (row is None or row["pid"] != pid):
                return None
            mark_wait = None
            if kind in (None, "declared"):
                mark_row = c.execute(
                    "SELECT value FROM agent_marks WHERE agent_id=? AND kind=?",
                    (agent_id, DECLARED_WAIT_MARK),
                ).fetchone()
                if mark_row is not None:
                    mark_wait = self._mark_to_declared_wait(agent_id, mark_row["value"])
            current_since = row["since"] if row is not None else mark_wait.since if mark_wait else None
            if since is not None and current_since != since:
                return None
            if kind in (None, "background") and (ended := self._take_ended_wait_tx(c, agent_id)) and record_spell:
                self._record_wait_spell_tx(c, agent_id, ended["ended"] - ended["since"], now)
            if row is None and mark_wait is None:
                return None
            cleared: list[AgentWait] = []
            if row is not None:
                w = self._row_to_agent_wait(row)
                cleared.append(w)
                c.execute("DELETE FROM agent_waits WHERE agent_id=?", (agent_id,))
            if mark_wait is not None and (row is None or row["kind"] != "declared"):
                cleared.append(mark_wait)
            if kind in (None, "declared") or (row is not None and row["kind"] == "declared"):
                c.execute("DELETE FROM agent_marks WHERE agent_id=? AND kind=?", (agent_id, DECLARED_WAIT_MARK))
                c.execute("UPDATE autopilot SET external_wait=NULL WHERE root_id=?", (agent_id,))
            elif kind in ("background", "job"):
                self._restore_declared_wait_tx(c, agent_id)
            moved = 0
            if background_session_ref is not None:
                moved = c.execute(
                    "UPDATE agents SET status='idle', status_since=? WHERE id=? AND status='waiting' "
                    "AND NOT EXISTS (SELECT 1 FROM agent_waits WHERE agent_id=agents.id) "
                    "AND NOT EXISTS (SELECT 1 FROM permission_requests WHERE agent_id=agents.id "
                    "AND channel IN ('hook', 'supervisor'))",
                    (now, agent_id),
                ).rowcount
            if record_spell:
                for w in cleared:
                    self._record_wait_spell_tx(c, agent_id, now - w.since, now)
            if relaunch_notice is not None:
                c.execute("INSERT INTO agent_marks (agent_id, kind, value) VALUES (?,?,?) "
                          "ON CONFLICT(agent_id, kind) DO UPDATE SET value=agent_marks.value || ? || excluded.value",
                          (agent_id, RELAUNCH_WAIT_NOTICE, mask(relaunch_notice), "\n\n"))
        if moved:
            bus.publish_agent(self, "agent.status", agent_id, status="idle")
        return cleared[0]

    def finish_agent_wait(self, agent_id: str, since: float, now: float, message: str) -> bool:
        """Atomically finish a declared wait on ``agent_id`` and enqueue its wake-up."""
        with self.tx() as c:
            row = c.execute(
                "SELECT * FROM agent_waits WHERE agent_id=? AND kind='declared' AND since=?",
                (agent_id, since),
            ).fetchone()
            mark_row = c.execute(
                "SELECT value FROM agent_marks WHERE agent_id=? AND kind=?",
                (agent_id, DECLARED_WAIT_MARK),
            ).fetchone()
            mark_wait = self._mark_to_declared_wait(agent_id, mark_row["value"]) if mark_row is not None else None
            if row is None and (mark_wait is None or mark_wait.since != since):
                return False
            if row is not None:
                c.execute("DELETE FROM agent_waits WHERE agent_id=? AND kind='declared' AND since=?",
                          (agent_id, since))
            c.execute("DELETE FROM agent_marks WHERE agent_id=? AND kind=?", (agent_id, DECLARED_WAIT_MARK))
            c.execute(
                "UPDATE autopilot SET external_wait=NULL, nudges=0, nudged_at=progress, nudged_time=? "
                "WHERE root_id=?",
                (now, agent_id),
            )
            dur = max(0.0, now - float(since))
            self._record_wait_spell_tx(c, agent_id, dur, now)
            c.execute(
                "UPDATE agents SET status='idle', status_since=? WHERE id=? AND status='waiting' "
                "AND NOT EXISTS (SELECT 1 FROM agent_waits WHERE agent_id=agents.id) "
                "AND NOT EXISTS (SELECT 1 FROM permission_requests WHERE agent_id=agents.id "
                "AND channel IN ('hook', 'supervisor'))",
                (now, agent_id),
            )
            c.execute("INSERT INTO inbox (agent_id, sender_id, body, created_at) VALUES (?,NULL,?,?)",
                      (agent_id, mask(message), now))
            return True

    def _ensure_wait_metrics_tx(self, c: sqlite3.Connection, agent_id: str, now: float) -> None:
        a = c.execute("SELECT workspace_id, profile, created_at FROM agents WHERE id=?", (agent_id,)).fetchone()
        repo_root = None
        profile = a["profile"] if a else None
        created = float(a["created_at"]) if a and a["created_at"] else now
        if a and a["workspace_id"]:
            ws = c.execute("SELECT repo_root FROM workspaces WHERE id=?", (a["workspace_id"],)).fetchone()
            if ws:
                repo_root = ws["repo_root"]
        c.execute(
            "INSERT INTO agent_wait_metrics (agent_id, repo_root, profile, created_at, updated_at) "
            "VALUES (?, ?, ?, ?, ?) "
            "ON CONFLICT(agent_id) DO UPDATE SET "
            "repo_root=COALESCE(agent_wait_metrics.repo_root, excluded.repo_root), "
            "profile=COALESCE(agent_wait_metrics.profile, excluded.profile)",
            (agent_id, repo_root, profile, created, now),
        )

    def _record_wait_event_tx(
        self, c: sqlite3.Connection, agent_id: str, metric: str, now: float,
        duration: float = 0.0, stall_activity: float | None = None,
    ) -> None:
        self._ensure_wait_metrics_tx(c, agent_id, now)
        inserted = c.execute(
            "INSERT INTO agent_wait_events (agent_id, recorded_at, metric, duration, stall_activity) "
            "VALUES (?, ?, ?, ?, ?) ON CONFLICT DO NOTHING",
            (agent_id, now, metric, duration, stall_activity),
        ).rowcount
        if not inserted:
            return
        c.execute(
            f"UPDATE agent_wait_metrics SET {metric}={metric}+1, "
            "wait_seconds=wait_seconds+?, updated_at=? WHERE agent_id=?",
            (duration, now, agent_id),
        )

    def _record_wait_spell_tx(self, c: sqlite3.Connection, agent_id: str, duration: float, now: float) -> None:
        self._record_wait_event_tx(c, agent_id, "wait_spells", now, max(0.0, duration))

    def record_wait_reminder(self, agent_id: str, bg_nonempty: bool, now: float | None = None) -> None:
        now = time.time() if now is None else now
        col = "reminders_bg_nonempty" if bg_nonempty else "reminders_bg_empty"
        with self.tx() as c:
            self._record_wait_event_tx(c, agent_id, col, now)

    def record_wait_ceiling_hit(self, agent_id: str, now: float | None = None) -> None:
        now = time.time() if now is None else now
        with self.tx() as c:
            self._record_wait_event_tx(c, agent_id, "ceiling_hits", now)

    def record_stall_alert(self, agent_id: str, now: float | None = None, *, activity: float | None = None) -> None:
        now = time.time() if now is None else now
        with self.tx() as c:
            self._record_wait_event_tx(c, agent_id, "stall_alerts", now, stall_activity=activity)

    def get_wait_metrics(self, agent_id: str) -> AgentWaitMetrics | None:
        row = self.conn.execute("SELECT * FROM agent_wait_metrics WHERE agent_id=?", (agent_id,)).fetchone()
        return _load(AgentWaitMetrics, row) if row else None

    def list_wait_metrics(
        self,
        repo_root: str | None = None,
        since: float | None = None,
        until: float | None = None,
    ) -> list[AgentWaitMetrics]:
        clauses, params = [], []
        if repo_root is not None:
            clauses.append(_same_path("repo_root"))
            params.append(_path_arg(repo_root))
        if since is not None:
            clauses.append("e.recorded_at>=?")
            params.append(since)
        if until is not None:
            clauses.append("e.recorded_at<?")
            params.append(until)
        where = f" WHERE {' AND '.join(clauses)}" if clauses else ""
        if since is None and until is None:
            sql = f"SELECT * FROM agent_wait_metrics{where} ORDER BY updated_at DESC, agent_id ASC"
        else:
            # Old aggregate-only rows still contribute to lifetime metrics, but
            # there is no event date to assign their counters to a window.
            sql = (
                "SELECT m.agent_id, m.repo_root, m.profile, m.created_at, MAX(e.recorded_at) AS updated_at, "
                "SUM(e.metric='reminders_bg_empty') AS reminders_bg_empty, "
                "SUM(e.metric='reminders_bg_nonempty') AS reminders_bg_nonempty, "
                "SUM(e.metric='wait_spells') AS wait_spells, SUM(e.duration) AS wait_seconds, "
                "SUM(e.metric='ceiling_hits') AS ceiling_hits, SUM(e.metric='stall_alerts') AS stall_alerts "
                "FROM agent_wait_events e JOIN agent_wait_metrics m ON m.agent_id=e.agent_id"
                f"{where} GROUP BY m.agent_id ORDER BY updated_at DESC, m.agent_id ASC"
            )
        rows = self.conn.execute(sql, tuple(params)).fetchall()
        return [_load(AgentWaitMetrics, r) for r in rows]

    def record_background_command_run(
        self,
        repo_root: str,
        command: str,
        duration_seconds: float,
        finished_at: float | None = None,
        *,
        norm_command: str | None = None,
        max_progress_gap_seconds: float | None = None,
    ) -> None:
        """Record a finished background command or owned job run in ``background_command_runs``."""
        now = time.time() if finished_at is None else float(finished_at)
        key = norm_command if norm_command is not None else normalize_background_command(command)
        if not key or (norm_command is None and key.startswith("job:")):
            return
        gap = max(0.0, float(max_progress_gap_seconds)) if max_progress_gap_seconds is not None else None
        with self.tx() as c:
            c.execute(
                "INSERT INTO background_command_runs "
                "(repo_root, norm_command, raw_command, duration_seconds, finished_at, max_progress_gap_seconds) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (paths.native(repo_root), key, mask((command or "").strip()[:500]), max(0.0, float(duration_seconds)),
                 now, gap),
            )

    def background_command_durations(self, repo_root: str, command: str, limit: int = 50) -> list[float]:
        """Legacy background-wait duration lookup. Ignores versioned owned-job keys."""
        norm = normalize_background_command(command)
        if not norm or norm.startswith("job:"):
            return []
        rows = self.conn.execute(
            "SELECT duration_seconds FROM background_command_runs "
            f"WHERE {_same_path('repo_root')} AND norm_command=? ORDER BY id DESC LIMIT ?",
            (_path_arg(repo_root), norm, limit),
        ).fetchall()
        return [float(r["duration_seconds"]) for r in rows]

    def record_owned_command_run(self, job, duration: float, gap: float, *, before: float) -> bool:
        """Record a successful job once, even when completion is seen again after restart."""
        with self.tx() as c:
            # Keep the completion marker on the job so distinct runs with
            # identical timing still yield separate samples.
            claimed = c.execute(
                "UPDATE jobs SET parser_state=json_set(COALESCE(parser_state, '{}'), '$.history_recorded', 1) "
                "WHERE id=? AND source='owned' AND lifecycle='succeeded' AND exit_code=0 "
                "AND term_signal IS NULL AND log_truncated=0 AND started_at=? AND finished_at=? "
                "AND parser_state IS ? AND COALESCE(json_extract(parser_state, '$.history_recorded'), 0)=0",
                (job.id, job.started_at, job.finished_at, job.parser_state),
            )
            if not claimed.rowcount:
                return False
            c.execute(
                "INSERT INTO background_command_runs "
                "(repo_root, norm_command, raw_command, duration_seconds, finished_at, max_progress_gap_seconds) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (paths.native(job.repo_root), job.command_key, mask(job.command_display)[:500], duration,
                 job.finished_at, gap),
            )
            self._prune_owned_command_runs(c, before, job.repo_root)
        return True

    def list_owned_command_runs(
        self,
        repo_root: str,
        command_key: str,
        *,
        since: float | None = None,
        limit: int = 20,
    ) -> list[BackgroundCommandRun]:
        """Query only versioned owned-job samples matching ``command_key``."""
        if not command_key.startswith(OWNED_JOB_KEY_PREFIX):
            return []
        if since is None:
            rows = self.conn.execute(
                "SELECT * FROM background_command_runs "
                f"WHERE {_same_path('repo_root')} AND norm_command=? AND max_progress_gap_seconds IS NOT NULL "
                "ORDER BY finished_at DESC, id DESC LIMIT ?",
                (_path_arg(repo_root), command_key, limit),
            ).fetchall()
        else:
            rows = self.conn.execute(
                "SELECT * FROM background_command_runs "
                f"WHERE {_same_path('repo_root')} AND norm_command=? AND max_progress_gap_seconds IS NOT NULL "
                "AND finished_at>=? "
                "ORDER BY finished_at DESC, id DESC LIMIT ?",
                (_path_arg(repo_root), command_key, float(since), limit),
            ).fetchall()
        return [_load(BackgroundCommandRun, r) for r in rows]

    def prune_owned_command_runs(self, before: float, *, repo_root: str | None = None) -> int:
        """Delete versioned owned-job history samples older than ``before``."""
        with self.tx() as c:
            return self._prune_owned_command_runs(c, before, repo_root)

    @staticmethod
    def _prune_owned_command_runs(c: sqlite3.Connection, before: float, repo_root: str | None) -> int:
        sql = "DELETE FROM background_command_runs WHERE norm_command GLOB ? AND finished_at<?"
        params = (f"{OWNED_JOB_KEY_PREFIX}*", before)
        if repo_root is not None:
            return c.execute(f"{sql} AND {_same_path('repo_root')}", (*params, _path_arg(repo_root))).rowcount
        return c.execute(sql, params).rowcount

    # -- jobs & job incidents (brindle.jobs) ----------------------------------

    def add_job(self, job):
        """Insert a new ``Job`` row and return it."""
        from brindle.jobs import Job

        cols = [f.name for f in fields(Job)]
        placeholders = ", ".join("?" for _ in cols)
        values = [getattr(job, col) for col in cols]
        with self.tx() as c:
            c.execute(f"INSERT INTO jobs ({', '.join(cols)}) VALUES ({placeholders})", values)
            row = c.execute("SELECT * FROM jobs WHERE id=?", (job.id,)).fetchone()
        return _load(Job, row)

    def get_job(self, job_id: str):
        """Return the ``Job`` row for ``job_id``, or None."""
        from brindle.jobs import Job

        row = self.conn.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone()
        return _load(Job, row) if row else None

    def get_job_by_request_key(self, owner_agent_id: str, request_key: str):
        """Return ``owner_agent_id``'s job for ``request_key``, or None."""
        from brindle.jobs import Job

        row = self.conn.execute(
            "SELECT * FROM jobs WHERE owner_agent_id=? AND request_key=?",
            (owner_agent_id, request_key),
        ).fetchone()
        return _load(Job, row) if row else None

    def list_jobs(
        self,
        *,
        owner_agent_id: str | None = None,
        workspace_id: str | None = None,
        lifecycles: tuple[str, ...] | list[str] | set[str] | frozenset[str] | None = None,
    ) -> list:
        """List ``Job`` rows filtered by owner, workspace, and/or lifecycle states."""
        from brindle.jobs import Job

        clauses: list[str] = []
        params: list[object] = []
        if owner_agent_id is not None:
            clauses.append("owner_agent_id=?")
            params.append(owner_agent_id)
        if workspace_id is not None:
            clauses.append("workspace_id=?")
            params.append(workspace_id)
        if lifecycles is not None:
            states = tuple(lifecycles)
            if not states:
                return []
            clauses.append(f"lifecycle IN ({', '.join('?' for _ in states)})")
            params.extend(states)
        where = f" WHERE {' AND '.join(clauses)}" if clauses else ""
        rows = self.conn.execute(f"SELECT * FROM jobs{where} ORDER BY created_at ASC, id ASC", params).fetchall()
        return [_load(Job, r) for r in rows]

    def list_active_jobs(self, *, due_before: float | None = None) -> list:
        """List active (`starting` or `running`) jobs, optionally due by ``due_before``."""
        from brindle.jobs import ACTIVE_LIFECYCLES, Job

        states = tuple(sorted(ACTIVE_LIFECYCLES))
        marks = ", ".join("?" for _ in states)
        if due_before is None:
            rows = self.conn.execute(
                f"SELECT * FROM jobs WHERE lifecycle IN ({marks}) ORDER BY due_at ASC, created_at ASC",
                states,
            ).fetchall()
        else:
            rows = self.conn.execute(
                f"SELECT * FROM jobs WHERE lifecycle IN ({marks}) AND (due_at IS NULL OR due_at<=?) "
                "ORDER BY due_at ASC, created_at ASC",
                (*states, float(due_before)),
            ).fetchall()
        return [_load(Job, r) for r in rows]

    def update_job(self, job_id: str, **updates: object):
        """Update columns on ``job_id`` and return the updated ``Job`` (or None if missing)."""
        from brindle.jobs import Job

        if not updates:
            return self.get_job(job_id)
        valid = {f.name for f in fields(Job)} - {"id"}
        unknown = set(updates) - valid
        if unknown:
            raise ValueError(f"Unknown job columns: {', '.join(sorted(unknown))}")
        cols = ", ".join(f"{k}=?" for k in updates)
        with (nullcontext(self.conn) if self.conn.in_transaction else self.tx()) as c:
            c.execute(f"UPDATE jobs SET {cols} WHERE id=?", (*updates.values(), job_id))
            row = c.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone()
        return _load(Job, row) if row else None

    def delete_unreferenced_job(self, job_id: str) -> bool:
        """Delete ``job_id`` only if no ``agent_waits`` row references it."""
        with self.tx() as c:
            cur = c.execute(
                "DELETE FROM jobs WHERE id=? AND NOT EXISTS (SELECT 1 FROM agent_waits WHERE job_id=?)",
                (job_id, job_id),
            )
            return cur.rowcount == 1

    def reserve_or_get_job(self, job):
        """Atomically insert ``job`` or return the existing row for ``(owner_agent_id, request_key)``."""
        from brindle.jobs import Job

        cols = [f.name for f in fields(Job)]
        placeholders = ", ".join("?" for _ in cols)
        values = [getattr(job, col) for col in cols]
        with self.tx() as c:
            existing = c.execute(
                "SELECT * FROM jobs WHERE owner_agent_id=? AND request_key=?",
                (job.owner_agent_id, job.request_key),
            ).fetchone()
            if existing is not None:
                return _load(Job, existing), False
            c.execute(f"INSERT INTO jobs ({', '.join(cols)}) VALUES ({placeholders})", values)
            row = c.execute("SELECT * FROM jobs WHERE id=?", (job.id,)).fetchone()
        return _load(Job, row), True

    def acknowledge_job_receipt_row(self, job_id: str, now: float):
        """Atomically mark a reserved job's receipt acknowledged."""
        from brindle.jobs import Job

        with self.tx() as c:
            cur = c.execute(
                "UPDATE jobs SET receipt_state='acknowledged', receipt_acked_at=? "
                "WHERE id=? AND lifecycle='reserved' AND receipt_state='reserved'",
                (float(now), job_id),
            )
            row = c.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone()
        return (_load(Job, row) if row else None), (cur.rowcount == 1)

    def abandon_job_reservation_row(self, job_id: str, reason: str, now: float):
        """Atomically abandon an unacknowledged pending job reservation."""
        from brindle.jobs import Job

        with self.tx() as c:
            cur = c.execute(
                "UPDATE jobs SET lifecycle='abandoned', receipt_state='abandoned', finished_at=?, failure_reason=? "
                "WHERE id=? AND lifecycle='reserved' AND receipt_state='reserved'",
                (float(now), reason, job_id),
            )
            row = c.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone()
        return (_load(Job, row) if row else None), (cur.rowcount == 1)

    def list_expired_job_reservations(self, now: float) -> list:
        """List unacknowledged reserved jobs whose ``reservation_expires_at`` is at or before ``now``."""
        from brindle.jobs import Job

        rows = self.conn.execute(
            "SELECT * FROM jobs WHERE lifecycle='reserved' AND receipt_state='reserved' "
            "AND reservation_expires_at IS NOT NULL AND reservation_expires_at<=? "
            "ORDER BY created_at ASC, id ASC",
            (float(now),),
        ).fetchall()
        return [_load(Job, r) for r in rows]

    def claim_job_launch(self, job_id: str):
        """Atomically transition an acknowledged reserved job to ``starting`` so it launches at most once."""
        from brindle.jobs import Job

        with self.tx() as c:
            cur = c.execute(
                "UPDATE jobs SET lifecycle='starting' "
                "WHERE id=? AND lifecycle='reserved' AND receipt_state='acknowledged'",
                (job_id,),
            )
            row = c.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone()
        return (_load(Job, row) if row else None), (cur.rowcount == 1)

    def add_job_incident(self, incident):
        """Insert a ``JobIncident`` row and return the persisted instance with its assigned id."""
        from brindle.jobs import JobIncident

        cols = [f.name for f in fields(JobIncident) if f.name != "id"]
        placeholders = ", ".join("?" for _ in cols)
        values = [getattr(incident, col) for col in cols]
        with self.tx() as c:
            cur = c.execute(f"INSERT INTO job_incidents ({', '.join(cols)}) VALUES ({placeholders})", values)
            row = c.execute("SELECT * FROM job_incidents WHERE id=?", (cur.lastrowid,)).fetchone()
        return _load(JobIncident, row)

    def get_job_incident(self, job_id: str, generation: int | None = None):
        """Return a specific ``(job_id, generation)`` incident or the latest generation for ``job_id``."""
        from brindle.jobs import JobIncident

        if generation is None:
            row = self.conn.execute(
                "SELECT * FROM job_incidents WHERE job_id=? ORDER BY generation DESC LIMIT 1",
                (job_id,),
            ).fetchone()
        else:
            row = self.conn.execute(
                "SELECT * FROM job_incidents WHERE job_id=? AND generation=?",
                (job_id, int(generation)),
            ).fetchone()
        return _load(JobIncident, row) if row else None

    def get_open_job_incident(self, job_id: str):
        """Return the unresolved ``JobIncident`` for ``job_id``, if any."""
        from brindle.jobs import JobIncident

        row = self.conn.execute(
            "SELECT * FROM job_incidents WHERE job_id=? AND resolved_at IS NULL ORDER BY generation DESC LIMIT 1",
            (job_id,),
        ).fetchone()
        return _load(JobIncident, row) if row else None

    def list_job_incidents(
        self,
        *,
        job_id: str | None = None,
        open_only: bool = False,
        due_before: float | None = None,
    ) -> list:
        """List ``JobIncident`` rows ordered by ``(due_at, id)``."""
        from brindle.jobs import JobIncident

        clauses: list[str] = []
        params: list[object] = []
        if job_id is not None:
            clauses.append("job_id=?")
            params.append(job_id)
        if open_only:
            clauses.append("resolved_at IS NULL")
        if due_before is not None:
            clauses.append("due_at<=?")
            params.append(float(due_before))
        where = f" WHERE {' AND '.join(clauses)}" if clauses else ""
        rows = self.conn.execute(f"SELECT * FROM job_incidents{where} ORDER BY due_at ASC, id ASC", params).fetchall()
        return [_load(JobIncident, r) for r in rows]

    def update_job_incident(self, incident_id: int, **updates: object):
        """Update columns on ``job_incidents.id == incident_id`` and return the updated row."""
        from brindle.jobs import JobIncident

        if not updates:
            row = self.conn.execute("SELECT * FROM job_incidents WHERE id=?", (incident_id,)).fetchone()
            return _load(JobIncident, row) if row else None
        valid = {f.name for f in fields(JobIncident)} - {"id"}
        unknown = set(updates) - valid
        if unknown:
            raise ValueError(f"Unknown job_incidents columns: {', '.join(sorted(unknown))}")
        cols = ", ".join(f"{k}=?" for k in updates)
        with self.tx() as c:
            c.execute(f"UPDATE job_incidents SET {cols} WHERE id=?", (*updates.values(), incident_id))
            row = c.execute("SELECT * FROM job_incidents WHERE id=?", (incident_id,)).fetchone()
        return _load(JobIncident, row) if row else None

    def bump_progress(self, root_id: str) -> None:
        with (nullcontext(self.conn) if self.conn.in_transaction else self.tx()) as c:
            c.execute("UPDATE autopilot SET progress=progress+1, nudges=0 WHERE root_id=?", (root_id,))

    def set_milestones(self, root_id: str, items: list[tuple]) -> None:
        """Replace the session's milestones with ``(title, check_cmd, detail[, profile[, repo[, phase]]])`` items.
        A row that keeps its title keeps its kind (a small-fix row stays one)."""
        with (nullcontext(self.conn) if self.conn.in_transaction else self.tx()) as c:
            kinds = {r["title"]: r["kind"] for r in c.execute(
                "SELECT m.title, k.kind FROM milestones m JOIN milestone_kinds k ON k.milestone_id=m.id "
                "WHERE m.root_id=?", (root_id,))}
            c.execute("DELETE FROM milestones WHERE root_id=?", (root_id,))
            for i, (title, check, detail, *rest) in enumerate(items, start=1):
                cur = c.execute(
                    "INSERT INTO milestones (root_id, position, title, check_cmd, detail, profile, repo) "
                    "VALUES (?,?,?,?,?,?,?)",
                    (root_id, i, title, check, detail, rest[0] if rest else None,
                     rest[1] if len(rest) > 1 else None),
                )
                if len(rest) > 2 and rest[2]:
                    c.execute("INSERT INTO milestone_phases (milestone_id, phase) VALUES (?,?)",
                              (cur.lastrowid, rest[2]))
                if title in kinds:
                    c.execute("INSERT INTO milestone_kinds (milestone_id, kind) VALUES (?,?)",
                              (cur.lastrowid, kinds[title]))

    def add_small_fix(self, root_id: str, title: str) -> str:
        """Append a small-fix row (``SMALL_FIX``) to the session's goal and
        return its title, made unique among the goal's milestones."""
        with self.tx() as c:
            taken = {r["title"] for r in c.execute("SELECT title FROM milestones WHERE root_id=?", (root_id,))}
            unique, n = title, 2
            while unique in taken:
                unique, n = f"{title} ({n})", n + 1
            pos = c.execute("SELECT COALESCE(MAX(position), 0) + 1 FROM milestones WHERE root_id=?",
                            (root_id,)).fetchone()[0]
            cur = c.execute("INSERT INTO milestones (root_id, position, title, detail) VALUES (?,?,?,?)",
                            (root_id, pos, unique, "Small fix: done when its branch merges."))
            c.execute("INSERT INTO milestone_kinds (milestone_id, kind) VALUES (?,?)", (cur.lastrowid, SMALL_FIX))
        return unique

    # -- goal archives (autopilot.restore_archived_goal) ----------------------

    _GOALS_OF_AGENT = "SELECT p.root_id FROM autopilot p WHERE p.root_id=? AND p.goal IS NOT NULL"
    _GOALS_IN_WORKSPACE = ("SELECT p.root_id FROM autopilot p JOIN agents a ON a.id=p.root_id "
                           "WHERE a.workspace_id=? AND p.goal IS NOT NULL")
    # An archive a new session may take: not taken yet, and its session gone.
    _ARCHIVE_FREE = ("restored_by IS NULL AND NOT EXISTS "
                     "(SELECT 1 FROM agents WHERE agents.id=goal_archives.root_id)")

    def archive_goals(self, *, root_id: str | None = None, workspace_id: str | None = None) -> None:
        """Archive the goal of session ``root_id``, or of every session at home
        in ``workspace_id``, now: for a caller about to remove what the archive
        reads (the worktree its goal file may sit in, the branch), before
        deleting the rows, which archives again. An archive isn't taken back
        while its session's row is still there. ``GoalArchiveError`` (as from
        ``delete_agent`` and ``delete_workspace``): the caller keeps the session."""
        if root_id is not None:
            kept = self._goal_archive_extras(self._GOALS_OF_AGENT, (root_id,))
        else:
            kept = self._goal_archive_extras(self._GOALS_IN_WORKSPACE, (workspace_id,))
        if kept:
            with self._goal_archive_tx(kept):
                self._archive_goals(kept)

    @contextmanager
    def _goal_archive_tx(self, kept: dict[str, dict]) -> Iterator[sqlite3.Connection]:
        from brindle.milestone_gate import landing_owner_lock

        with ExitStack() as locks:
            for root_id in sorted(kept):
                locks.enter_context(landing_owner_lock(root_id))
            with self.tx() as c:
                yield c

    def _goal_archive_extras(self, sql: str, args: tuple) -> dict[str, dict]:
        """For each session root ``sql`` selects, what only git and the files
        can say: its repo and branch, the branch's tip and its goal file's
        text (``autopilot.archive_extras``). Read before the deleting
        transaction, so no git or file read holds the write lock. Never raises."""
        roots = [r[0] for r in self.conn.execute(sql, args)]
        if not roots:
            return {}
        from brindle import autopilot

        kept = {r: autopilot.archive_extras(self, r) for r in roots}
        for root_id, extra in kept.items():
            if not extra.get("unmarked"):
                continue
            row = self.conn.execute("SELECT branch_mark FROM goal_archives WHERE root_id=?", (root_id,)).fetchone()
            if row is None or row["branch_mark"] is None:   # an earlier archive didn't mark it either
                raise GoalArchiveError(
                    f"session {root_id}'s branch {extra.get('branch')} couldn't be marked in its git config, "
                    "so its goal couldn't be archived; the session is kept for a later try")
        return kept

    def _archive_goals(self, kept: dict[str, dict]) -> None:
        """Copy the goal of each session in ``kept`` (root -> its extras) into
        goal_archives, milestones and their results included, inside the
        caller's transaction: the rows they come from are deleted in it."""
        from brindle.pro import session_log

        c = self.conn
        for root_id, extra in kept.items():
            ap = self.get_autopilot(root_id)
            if ap is None or not ap.goal:
                continue
            goal = {
                "goal": ap.goal, "detail": ap.detail, "summary": ap.summary, "state": ap.state,
                "goal_sha": ap.goal_sha, "audit_sha": ap.audit_sha, "audit_ok": ap.audit_ok,
                "audit_history": ap.audit_history, "plan_offer": ap.plan_offer,
                "offer_goal_at": ap.offer_goal_at, "reached_at": self.mark(root_id, GOAL_REACHED_MARK),
                "private": session_log.private_here(self, root_id),
                "milestones": [{**{k: getattr(m, k) for k in _ARCHIVED_MILESTONE},
                                "push_marks": after_push_marks(self, m)} for m in self.milestones(root_id)],
            }
            # Archived again (an earlier one before teardown): what can no longer
            # be read (a removed worktree's goal file, a deleted branch) keeps
            # what the earlier one read.
            c.execute(
                "INSERT INTO goal_archives (root_id, repo_root, branch, tip, branch_mark, archived_at, goal, "
                "goals_text) VALUES (?,?,?,?,?,?,?,?) ON CONFLICT(root_id) DO UPDATE SET "
                "repo_root=COALESCE(excluded.repo_root, repo_root), branch=COALESCE(excluded.branch, branch), "
                "tip=COALESCE(excluded.tip, tip), branch_mark=COALESCE(excluded.branch_mark, branch_mark), "
                "archived_at=excluded.archived_at, goal=excluded.goal, "
                "goals_text=COALESCE(excluded.goals_text, goals_text), restored_by=NULL, restored_at=NULL",
                (root_id, extra.get("repo_root") and paths.native(extra["repo_root"]), extra.get("branch"),
                 extra.get("tip"), extra.get("branch_mark"), time.time(), json.dumps(goal), extra.get("goals_text")))

    def goal_archive_for(self, repo_root: str, branch: str) -> GoalArchive | None:
        """The newest goal archived from a deleted session on ``branch`` that
        no session has taken back yet."""
        row = self.conn.execute(
            f"SELECT * FROM goal_archives WHERE {_same_path('repo_root')} AND branch=? AND {self._ARCHIVE_FREE} "
            "ORDER BY archived_at DESC LIMIT 1", (_path_arg(repo_root), branch)).fetchone()
        return _load(GoalArchive, row) if row else None

    def carry_goal_reached(self, root_id: str, reached_at: str | None, done: bool) -> None:
        """Session ``root_id`` is given a goal first reached at ``reached_at`` (its GOAL_REACHED_MARK), in the
        caller's transaction and once the goal's state is written. ``done`` with no time: not known."""
        self.conn.execute("DELETE FROM agent_marks WHERE agent_id=? AND kind=?", (root_id, GOAL_REACHED_MARK))
        if reached_at is not None or done:
            self.conn.execute("INSERT INTO agent_marks (agent_id, kind, value) VALUES (?,?,?)",
                              (root_id, GOAL_REACHED_MARK, reached_at or "0"))

    def restore_goal_archive(self, archived_root: str, root_id: str) -> bool:
        """Give session ``root_id`` the goal archived from ``archived_root``,
        milestones with their results, in one transaction that also marks the
        archive taken. False, with nothing changed, when another session took
        it first, its own session is still there (archived ahead of a removal
        that then didn't happen), or ``root_id`` has a goal of its own.
        A private session's goal makes ``root_id`` private too."""
        from brindle.pro import session_log

        with self.tx() as c:
            row = c.execute(f"SELECT goal, archived_at FROM goal_archives WHERE root_id=? AND {self._ARCHIVE_FREE}",
                            (archived_root,)).fetchone()
            own = c.execute("SELECT goal FROM autopilot WHERE root_id=?", (root_id,)).fetchone()
            if row is None or own is None or own["goal"]:
                return False
            c.execute("UPDATE goal_archives SET restored_by=?, restored_at=? WHERE root_id=?",
                      (root_id, time.time(), archived_root))
            g = json.loads(row["goal"])
            if session_log.goal_private(self, archived_root, bool(g.get("private")), row["archived_at"]):
                session_log.start_private(c, root_id)     # with the goal, so neither is ever offered
            fields: dict[str, object] = {
                "goal": g["goal"], "detail": g.get("detail"), "summary": g.get("summary"),
                # A finished goal stays finished; anything in flight starts over.
                "state": "done" if g.get("state") == "done" else "running",
                "goal_sha": g.get("goal_sha"), "audit_sha": g.get("audit_sha"), "audit_ok": g.get("audit_ok"),
                "audit_history": g.get("audit_history"),
            }
            if g.get("plan_offer") is not None:
                fields["plan_offer"] = g["plan_offer"]
            if g.get("offer_goal_at") is not None:
                fields["offer_goal_at"] = g["offer_goal_at"]
            self.update_autopilot(root_id, **fields)
            self.carry_goal_reached(root_id, g.get("reached_at"), g.get("state") == "done")
            ms = g.get("milestones") or []
            self.set_milestones(root_id, [(m["title"], m["check_cmd"], m["detail"], m["profile"], m["repo"],
                                           m["phase_name"]) for m in ms])
            for restored, m in zip(self.milestones(root_id), ms, strict=True):
                restore_after_push_marks(self, restored, m.get("push_marks", {}))
                position = restored.position
                c.execute(
                    "UPDATE milestones SET status=?, checked_at=?, output=?, checked_sha=?, passed_sha=?, "
                    "state=?, state_why=?, ever_passed=? WHERE root_id=? AND position=?",
                    (m["status"], m["checked_at"], m["output"], m["checked_sha"], m["passed_sha"], m["state"],
                     m["state_why"], m["ever_passed"], root_id, position))
                if m.get("kind"):   # archives from before kinds have none
                    c.execute("INSERT OR REPLACE INTO milestone_kinds (milestone_id, kind) "
                              "SELECT id, ? FROM milestones WHERE root_id=? AND position=?",
                              (m["kind"], root_id, position))
            self.bump_progress(root_id)
        return True

    def milestones(self, root_id: str) -> list[Milestone]:
        rows = self.conn.execute(
            "SELECT m.*, p.phase AS phase_name, k.kind AS kind FROM milestones m "
            "LEFT JOIN milestone_phases p ON p.milestone_id=m.id "
            "LEFT JOIN milestone_kinds k ON k.milestone_id=m.id WHERE m.root_id=? ORDER BY m.position",
            (root_id,),
        )
        return [_load(Milestone, r) for r in rows]

    def record_check(self, milestone_id: int, passed: bool, output: str,
                     sha: str | None = None, *, passed_sha: str | None = None,
                     state: str | None = None, state_why: str | None = None,
                     ever_passed: int | None = None) -> None:
        """``passed_sha`` defaults to ``sha`` on a pass and is kept on a fail.
        ``state`` (see ``check_state``) defaults to the one the output implies;
        ``status`` stays passed/failed for everything that only asks whether
        the milestone is done."""
        if state is None:
            state, state_why = check_state(passed, output, False)
        with (nullcontext(self.conn) if self.conn.in_transaction else self.tx()) as c:
            c.execute(
                "UPDATE milestones SET status=?, checked_at=?, output=?, checked_sha=?, "
                "passed_sha=COALESCE(?, passed_sha), state=?, state_why=?, "
                "ever_passed=COALESCE(?, ever_passed) WHERE id=?",
                ("passed" if passed else "failed", time.time(), output, sha,
                 passed_sha or (sha if passed else None), state, state_why,
                 1 if passed else ever_passed, milestone_id),
            )

    # -- reviews -------------------------------------------------------------

    def add_review(self, workspace_id: str, sha: str, reviewer_id: str | None,
                   approved: bool, summary: str) -> None:
        """Save the verdict and its review slot/start time together, so agent
        cleanup cannot change which earlier verdicts it supersedes.
        Missing reviewers leave the supersession metadata unknown."""
        with self.tx() as c:
            reviewer = c.execute("SELECT review_slot, created_at FROM agents WHERE id=?",
                                 (reviewer_id,)).fetchone()
            c.execute(
                "INSERT INTO reviews (workspace_id, sha, reviewer_id, approved, summary, created_at, "
                "review_slot, reviewer_created_at) VALUES (?,?,?,?,?,?,?,?)",
                (workspace_id, sha, reviewer_id, int(approved), mask(summary), time.time(),
                 reviewer["review_slot"] if reviewer else None,
                 reviewer["created_at"] if reviewer else None),
            )

    def latest_review(self, workspace_id: str, sha: str) -> Review | None:
        row = self.conn.execute(
            "SELECT * FROM reviews WHERE workspace_id=? AND sha=? ORDER BY id DESC LIMIT 1",
            (workspace_id, sha),
        ).fetchone()
        return _load(Review, row) if row else None

    def reviews_at(self, workspace_id: str, sha: str) -> list[Review]:
        """Each reviewer's latest review of ``sha``, oldest first."""
        rows = self.conn.execute(
            "SELECT * FROM reviews WHERE workspace_id=? AND sha=? ORDER BY id", (workspace_id, sha),
        ).fetchall()
        latest: dict[str | None, Review] = {}
        for row in rows:
            r = _load(Review, row)
            latest.pop(r.reviewer_id, None)
            latest[r.reviewer_id] = r
        return list(latest.values())

    def last_review(self, workspace_id: str) -> Review | None:
        """The most recent review of ``workspace_id`` at any sha, for incremental
        re-review: compare its sha against the current HEAD to see what's new."""
        row = self.conn.execute(
            "SELECT * FROM reviews WHERE workspace_id=? ORDER BY id DESC LIMIT 1",
            (workspace_id,),
        ).fetchone()
        return _load(Review, row) if row else None

    def claim_review(self, workspace_id: str, sha: str, slot: str,
                     held: tuple[str | None, float] | None = None) -> float | None:
        """Claim the reviewer of ``workspace_id`` at ``sha`` (``slot``) for a
        dispatcher about to start it. Without ``held``, only an unclaimed
        commit; with it, only a claim still as ``review_claim`` read it. The
        claim's token for ``hold_review``, or None when another got it."""
        now = time.time()
        if held is None:
            cur = self.conn.execute("INSERT OR IGNORE INTO review_claims (workspace_id, sha, slot, agent_id,"
                                    " claimed_at) VALUES (?,?,?,NULL,?)",
                                    (workspace_id, sha, slot, now))
        else:
            cur = self.conn.execute(
                "UPDATE review_claims SET agent_id=NULL, claimed_at=? WHERE workspace_id=? AND sha=? "
                "AND slot=? AND agent_id IS ? AND claimed_at=?", (now, workspace_id, sha, slot, *held))
        return now if cur.rowcount == 1 else None

    def review_claim(self, workspace_id: str, sha: str, slot: str) -> tuple[str | None, float] | None:
        """``(agent_id, claimed_at)`` of the claim on that commit's reviewer, if any."""
        row = self.conn.execute("SELECT agent_id, claimed_at FROM review_claims WHERE workspace_id=? "
                                "AND sha=? AND slot=?", (workspace_id, sha, slot)).fetchone()
        return (row[0], row[1]) if row else None

    def review_slot(self, agent_id: str) -> str | None:
        """The slot of the claim ``agent_id`` was started under, if any."""
        row = self.conn.execute("SELECT slot FROM review_claims WHERE agent_id=?", (agent_id,)).fetchone()
        return row[0] if row else None

    def hold_review(self, workspace_id: str, sha: str, slot: str, token: float,
                    agent_id: str | None) -> None:
        """Name the reviewer started under the claim ``token``, or (None) give
        the claim up because none could start."""
        where = "workspace_id=? AND sha=? AND slot=? AND agent_id IS NULL AND claimed_at=?"
        if agent_id is None:
            self.conn.execute(f"DELETE FROM review_claims WHERE {where}", (workspace_id, sha, slot, token))
        else:
            self.conn.execute(f"UPDATE review_claims SET agent_id=? WHERE {where}",
                              (agent_id, workspace_id, sha, slot, token))

    def workspace_reviews(self, workspace_id: str) -> list[Review]:
        """Every review of ``workspace_id``, oldest first."""
        rows = self.conn.execute(
            "SELECT * FROM reviews WHERE workspace_id=? ORDER BY id", (workspace_id,))
        return [_load(Review, r) for r in rows]

    # -- merges --------------------------------------------------------------

    def set_merged(self, workspace_id: str, sha: str) -> None:
        with self.tx() as c:
            c.execute(
                "INSERT INTO merges (workspace_id, sha, merged_at) VALUES (?,?,?) "
                "ON CONFLICT(workspace_id) DO UPDATE SET sha=excluded.sha, "
                "merged_at=excluded.merged_at",
                (workspace_id, sha, time.time()),
            )

    def merged_sha(self, workspace_id: str) -> str | None:
        """The commit ``workspace_id``'s branch was last merged at, if it was."""
        row = self.conn.execute(
            "SELECT sha FROM merges WHERE workspace_id=?", (workspace_id,)).fetchone()
        return row[0] if row else None

    # -- predicted conflicts ---------------------------------------------------

    def conflict_notice(self, workspace_id: str, other_id: str) -> list[str] | None:
        """The files the supervisor was last told these two branches both
        changed, or None if it hasn't been told about the pair."""
        import json

        a, b = sorted((workspace_id, other_id))
        row = self.conn.execute(
            "SELECT files FROM conflict_notices WHERE workspace_id=? AND other_id=?", (a, b),
        ).fetchone()
        return json.loads(row[0]) if row else None

    def set_conflict_notice(self, workspace_id: str, other_id: str, files: list[str]) -> None:
        import json

        a, b = sorted((workspace_id, other_id))
        with self.tx() as c:
            c.execute(
                "INSERT INTO conflict_notices (workspace_id, other_id, files, created_at) "
                "VALUES (?,?,?,?) ON CONFLICT(workspace_id, other_id) DO UPDATE SET "
                "files=excluded.files, created_at=excluded.created_at",
                (a, b, json.dumps(list(files)), time.time()),
            )

    # -- check cache -----------------------------------------------------------

    def get_check(self, workspace_id: str, sha: str, command: str) -> CheckResult | None:
        row = self.conn.execute(
            "SELECT * FROM check_cache WHERE workspace_id=? AND sha=? AND command=?",
            (workspace_id, sha, command),
        ).fetchone()
        return _load(CheckResult, row) if row else None

    def record_task_check(self, workspace_id: str, command: str, ok: bool) -> None:
        rows = self.conn.execute(
            "SELECT t.id, t.agent_id FROM tasks t JOIN agents a ON a.id=t.agent_id "
            "WHERE a.workspace_id=? AND t.state='started'", (workspace_id,),
        ).fetchall()
        if not rows:
            return
        with self.tx() as c:
            c.executemany(
                "INSERT INTO task_check_outcomes (task_id, command, ok, checked_at) VALUES (?,?,?,?) "
                "ON CONFLICT(task_id, command) DO UPDATE SET ok=excluded.ok, checked_at=excluded.checked_at",
                [(r["id"], command, int(ok), time.time()) for r in rows],
            )
        for r in rows:
            bus.publish_agent(self, "task.checked", r["agent_id"], task_id=r["id"], command=command, ok=ok)

    def set_check(self, workspace_id: str, sha: str, command: str, ok: bool, output: str) -> None:
        with self.tx() as c:
            c.execute(
                "INSERT INTO check_cache (workspace_id, sha, command, ok, output, created_at) "
                "VALUES (?,?,?,?,?,?) ON CONFLICT(workspace_id, sha, command) DO UPDATE SET "
                "ok=excluded.ok, output=excluded.output, created_at=excluded.created_at",
                (workspace_id, sha, command, int(ok), mask(output), time.time()),
            )

    def get_tree_check(self, repo_root: str, tree: str, command: str):
        return self.conn.execute(
            # Newest first: a row from before folders were kept in one spelling may share the key.
            f"SELECT ok, output FROM check_tree_cache WHERE {_same_path('repo_root')} AND tree=? AND command=? "
            "ORDER BY created_at DESC LIMIT 1",
            (_path_arg(repo_root), tree, command),
        ).fetchone()

    def git_counts(self) -> dict[str, sqlite3.Row]:
        """Every workspace's last counted git status (see the git_counts table), by workspace id."""
        return {r["workspace_id"]: r for r in self.conn.execute("SELECT * FROM git_counts")}

    def set_git_counts(self, workspace_id: str, base_branch: str,
                       commits: tuple[str, str | None, str | None],
                       ahead: int, behind: int, dirty: int) -> None:
        with self.tx() as c:
            c.execute(
                "INSERT INTO git_counts (workspace_id, base_branch, head, local_base, origin_base,"
                " ahead, behind, dirty, counted_at) VALUES (?,?,?,?,?,?,?,?,?)"
                " ON CONFLICT(workspace_id) DO UPDATE SET base_branch=excluded.base_branch,"
                " head=excluded.head, local_base=excluded.local_base, origin_base=excluded.origin_base,"
                " ahead=excluded.ahead, behind=excluded.behind, dirty=excluded.dirty,"
                " counted_at=excluded.counted_at",
                (workspace_id, base_branch, *commits, ahead, behind, dirty, time.time()),
            )

    def set_tree_check(self, repo_root: str, tree: str, command: str, ok: bool, output: str) -> None:
        with self.tx() as c:
            c.execute(
                "INSERT INTO check_tree_cache (repo_root, tree, command, ok, output, created_at) "
                "VALUES (?,?,?,?,?,?) ON CONFLICT(repo_root, tree, command) DO UPDATE SET "
                "ok=excluded.ok, output=excluded.output, created_at=excluded.created_at",
                (paths.native(repo_root), tree, command, int(ok), mask(output), time.time()),
            )

    def check_duration(self, repo_root: str, command: str) -> float | None:
        """Seconds the last passing run of ``command`` took in ``repo_root``."""
        row = self.conn.execute(
            f"SELECT seconds FROM check_durations WHERE {_same_path('repo_root')} AND command=? "
            "ORDER BY updated_at DESC LIMIT 1",
            (_path_arg(repo_root), command),
        ).fetchone()
        return row["seconds"] if row else None

    def branch_check_duration(self, repo_root: str, branch: str, command: str) -> float | None:
        """Seconds the last passing run of ``command`` took on ``branch``."""
        return self.check_baselines(repo_root, branch, command)[0]

    def check_baselines(self, repo_root: str, branch: str, command: str) -> tuple[float | None, float | None]:
        """Read both baselines together, counting a single run only on its own branch."""
        root = _path_arg(repo_root)
        row = self.conn.execute(
            f"WITH local AS (SELECT seconds, updated_at FROM branch_check_durations WHERE {_same_path('repo_root')} "
            "AND branch=? AND command=? ORDER BY updated_at DESC LIMIT 1), "
            f"repo AS (SELECT seconds, updated_at FROM check_durations WHERE {_same_path('repo_root')} "
            "AND command=? ORDER BY updated_at DESC LIMIT 1) "
            "SELECT (SELECT seconds FROM local), (SELECT updated_at FROM local), "
            "(SELECT seconds FROM repo), (SELECT updated_at FROM repo)",
            (root, branch, command, root, command),
        ).fetchone()
        own, own_at, repo, repo_at = row
        return own, None if own_at == repo_at and own == repo else repo

    def set_check_duration(self, repo_root: str, command: str, seconds: float,
                           branch: str | None = None) -> None:
        repo_root = paths.native(repo_root)
        with self.tx() as c:
            # Both rows identify the same run, even when two runs take equally
            # long. Keep the timestamp distinct on coarse or frozen clocks.
            recorded = time.time()
            previous = c.execute(
                f"SELECT updated_at FROM check_durations WHERE {_same_path('repo_root')} AND command=? "
                "ORDER BY updated_at DESC LIMIT 1",
                (_path_arg(repo_root), command),
            ).fetchone()
            if previous and recorded <= previous[0]:
                recorded = math.nextafter(previous[0], math.inf)
            if branch is not None:
                c.execute(
                    "INSERT INTO branch_check_durations (repo_root, branch, command, seconds, updated_at) "
                    "VALUES (?,?,?,?,?) ON CONFLICT(repo_root, branch, command) DO UPDATE SET "
                    "seconds=excluded.seconds, updated_at=excluded.updated_at",
                    (repo_root, branch, command, seconds, recorded),
                )
            c.execute(
                "INSERT INTO check_durations (repo_root, command, seconds, updated_at) "
                "VALUES (?,?,?,?) ON CONFLICT(repo_root, command) DO UPDATE SET "
                "seconds=excluded.seconds, updated_at=excluded.updated_at",
                (repo_root, command, seconds, recorded),
            )

    def check_memory(self, repo_root: str, command: str) -> tuple[int, int] | None:
        """The average bytes of ``command``'s last run in ``repo_root`` and the workers it had."""
        row = self.conn.execute(
            f"SELECT peak_bytes, width FROM check_memory WHERE {_same_path('repo_root')} AND command=? "
            "ORDER BY updated_at DESC LIMIT 1",
            (_path_arg(repo_root), command),
        ).fetchone()
        return (row["peak_bytes"], row["width"]) if row else None

    def set_check_memory(self, repo_root: str, command: str, average_bytes: int, width: int) -> None:
        with self.tx() as c:
            c.execute(
                "INSERT INTO check_memory (repo_root, command, peak_bytes, width, updated_at) "
                "VALUES (?,?,?,?,?) ON CONFLICT(repo_root, command) DO UPDATE SET "
                "peak_bytes=excluded.peak_bytes, width=excluded.width, updated_at=excluded.updated_at",
                (paths.native(repo_root), command, average_bytes, width, time.time()),
            )

    def test_durations(self, repo_root: str, files: list[str]) -> dict[str, float]:
        """The recorded seconds of the tests in ``files``, by test id."""
        rows = self.conn.execute(
            f"SELECT test, seconds FROM test_durations WHERE {_same_path('repo_root')} "
            f"AND file IN ({','.join('?' * len(files))})",
            (_path_arg(repo_root), *files),
        ).fetchall()
        return {row["test"]: row["seconds"] for row in rows}

    def worker_startup(self, repo_root: str) -> float | None:
        row = self.conn.execute(f"SELECT seconds FROM worker_startup WHERE {_same_path('repo_root')}",
                                (_path_arg(repo_root),)).fetchone()
        return row["seconds"] if row else None

    def set_test_durations(self, repo_root: str, tests: list[tuple[str, str, float]],
                           startup: float | None) -> None:
        """Record (file, test id, seconds) of the tests a run ran, and its workers' ``startup``."""
        root = paths.native(repo_root)
        with self.tx() as c:
            c.executemany(
                "INSERT INTO test_durations (repo_root, file, test, seconds) VALUES (?,?,?,?) "
                "ON CONFLICT(repo_root, test) DO UPDATE SET file=excluded.file, seconds=excluded.seconds",
                [(root, *test) for test in tests],
            )
            if startup is not None:
                c.execute("INSERT INTO worker_startup (repo_root, seconds) VALUES (?,?) "
                          "ON CONFLICT(repo_root) DO UPDATE SET seconds=excluded.seconds", (root, startup))

    def increment_check_share(self, kind: str, *, timeout_rerun: bool, queue_wait_seconds: float,
                              idle_budget_wait_seconds: float = 0.0) -> None:
        self.conn.execute(
            "INSERT INTO check_share_counters (kind, runs, timeout_reruns, queue_wait_seconds, idle_budget_wait_seconds) "
            "VALUES (?, 1, ?, ?, ?) "
            "ON CONFLICT(kind) DO UPDATE SET runs = check_share_counters.runs + 1, "
            "timeout_reruns = check_share_counters.timeout_reruns + excluded.timeout_reruns, "
            "queue_wait_seconds = check_share_counters.queue_wait_seconds + excluded.queue_wait_seconds, "
            "idle_budget_wait_seconds = check_share_counters.idle_budget_wait_seconds + excluded.idle_budget_wait_seconds",
            (kind, int(timeout_rerun), queue_wait_seconds, idle_budget_wait_seconds),
        )

    # -- native subagents ----------------------------------------------------

    def start_native_subagent(self, sub_id: str, parent_id: str, agent_type: str | None) -> None:
        """Record a SubagentStart. One write: also prunes ``parent_id``'s own
        ended rows (older than NATIVE_SUBAGENT_PRUNE_AFTER) and abandoned
        still-"running" rows (older than NATIVE_SUBAGENT_STALE, e.g. a crash
        that skipped SubagentStop), so this table doesn't grow forever."""
        now = time.time()
        with self.tx() as c:
            c.execute(
                "DELETE FROM native_subagents WHERE parent_id=? AND "
                "((ended_at IS NOT NULL AND ended_at<?) OR (ended_at IS NULL AND started_at<?))",
                (parent_id, now - NATIVE_SUBAGENT_PRUNE_AFTER, now - NATIVE_SUBAGENT_STALE),
            )
            c.execute(
                "INSERT OR REPLACE INTO native_subagents (id, parent_id, agent_type, started_at, ended_at) "
                "VALUES (?,?,?,?,NULL)",
                (sub_id, parent_id, agent_type, now),
            )

    def stop_native_subagent(self, sub_id: str) -> None:
        with self.tx() as c:
            c.execute("UPDATE native_subagents SET ended_at=? WHERE id=?", (time.time(), sub_id))

    def end_native_subagents(self, parent_id: str) -> float:
        """Mark every still-running native subagent of ``parent_id`` as ended:
        for when the parent itself stops (paused or killed), since a dead
        parent's own SubagentStop hooks will never fire. Returns the time
        they were marked ended at, which ``reopen_native_subagents`` takes."""
        now = time.time()
        with self.tx() as c:
            c.execute(
                "UPDATE native_subagents SET ended_at=? WHERE parent_id=? AND ended_at IS NULL",
                (now, parent_id),
            )
        return now

    def reopen_native_subagents(self, parent_id: str, ended_at: float) -> None:
        """Undo ``end_native_subagents`` (which returned ``ended_at``) for a
        parent that didn't stop after all: those it ended run again, unless
        their own SubagentStop has ended them since."""
        with self.tx() as c:
            c.execute("UPDATE native_subagents SET ended_at=NULL WHERE parent_id=? AND ended_at=?",
                      (parent_id, ended_at))

    def native_subagents(self, parent_id: str) -> list[NativeSubagent]:
        rows = self.conn.execute(
            "SELECT * FROM native_subagents WHERE parent_id=? ORDER BY started_at", (parent_id,)
        )
        return [_load(NativeSubagent, r) for r in rows]

    # -- cloud login (brindle.login_pause) -------------------------------------

    def get_login_state(self, root_id: str) -> LoginState | None:
        row = self.conn.execute("SELECT * FROM login_state WHERE root_id=?", (root_id,)).fetchone()
        return _load(LoginState, row) if row else None

    def set_login_state(self, root_id: str, **fields: object) -> None:
        cols = ", ".join(fields)
        marks = ", ".join("?" for _ in fields)
        update = ", ".join(f"{k}=excluded.{k}" for k in fields)
        with self.tx() as c:
            if fields.keys() & {"state", "expired_at"}:
                before = c.execute("SELECT state, expired_at FROM login_state WHERE root_id=?", (root_id,)).fetchone()
                if before is None or any(fields[k] != before[k] for k in fields.keys() & {"state", "expired_at"}):
                    c.execute("INSERT INTO inbox_occurrences (source, generation) VALUES (?,1) "
                              "ON CONFLICT(source) DO UPDATE SET generation=generation+1", (f"login:{root_id}",))
            c.execute(f"INSERT INTO login_state (root_id, {cols}) VALUES (?, {marks}) "
                      f"ON CONFLICT(root_id) DO UPDATE SET {update}", (root_id, *fields.values()))

    # -- sidebar (one `brindle watch --sidebar` pane per session root) --------

    def get_sidebar_pane(self, root_id: str) -> str | None:
        row = self.conn.execute(
            "SELECT pane FROM sidebars WHERE root_id=?", (root_id,)
        ).fetchone()
        return row["pane"] if row else None

    def set_sidebar_pane(self, root_id: str, pane: str) -> None:
        with self.tx() as c:
            c.execute(
                "INSERT INTO sidebars (root_id, pane, updated_at) VALUES (?,?,?) "
                "ON CONFLICT(root_id) DO UPDATE SET pane=excluded.pane, updated_at=excluded.updated_at",
                (root_id, pane, time.time()),
            )

    def clear_sidebar_pane(self, root_id: str) -> None:
        with self.tx() as c:
            c.execute("DELETE FROM sidebars WHERE root_id=?", (root_id,))

    def all_native_subagents(self) -> dict[str, list[NativeSubagent]]:
        """Every native subagent worth showing, grouped by parent id: one
        bounded query for a whole dashboard snapshot instead of one per agent."""
        now = time.time()
        rows = self.conn.execute(
            "SELECT * FROM native_subagents WHERE (ended_at IS NULL AND started_at>?) "
            "OR (ended_at IS NOT NULL AND ended_at>?) ORDER BY started_at",
            (now - NATIVE_SUBAGENT_STALE, now - NATIVE_SUBAGENT_PRUNE_AFTER),
        )
        out: dict[str, list[NativeSubagent]] = {}
        for r in rows:
            sub = _load(NativeSubagent, r)
            out.setdefault(sub.parent_id, []).append(sub)
        return out

    # -- usage cache (brindle.usage) --------------------------------------------

    def get_usage_cache(self, path: str) -> sqlite3.Row | None:
        return self.conn.execute(
            "SELECT * FROM usage_cache WHERE path=?",
            (path,),  # spelling-ok: a transcript's cache, read and written with one str(path); a miss re-reads it
        ).fetchone()

    def set_usage_cache(self, path: str, size: int, input_tokens: int, output_tokens: int,
                        cache_read_tokens: int, cache_creation_tokens: int,
                        model: str | None, last_message_id: str | None,
                        inode: int | None = None) -> None:
        with self.tx() as c:
            c.execute(
                "INSERT INTO usage_cache (path, size, input_tokens, output_tokens, "
                "cache_read_tokens, cache_creation_tokens, model, last_message_id, updated_at, "
                "inode) VALUES (?,?,?,?,?,?,?,?,?,?) "
                "ON CONFLICT(path) DO UPDATE SET size=excluded.size, "
                "input_tokens=excluded.input_tokens, output_tokens=excluded.output_tokens, "
                "cache_read_tokens=excluded.cache_read_tokens, "
                "cache_creation_tokens=excluded.cache_creation_tokens, model=excluded.model, "
                "last_message_id=excluded.last_message_id, updated_at=excluded.updated_at, "
                "inode=excluded.inode",
                (path, size, input_tokens, output_tokens, cache_read_tokens, cache_creation_tokens,
                 model, last_message_id, time.time(), inode),
            )

    # -- history (brindle.history) ----------------------------------------------

    def add_history(self, repo_root: str, kind: str, *, agent_id: str | None = None,
                    branch: str | None = None, profile: str | None = None,
                    task: str | None = None, result: str | None = None,
                    tokens: str | None = None,
                    mark: tuple[str | None, int, int, int, int] | None = None) -> None:
        """Append a row, and (in the same transaction, so one never happens
        without the other) advance ``agent_id``'s usage mark to ``mark`` —
        ``(transcript_path, input_tokens, output_tokens, cache_read_tokens,
        cache_creation_tokens)`` — if given."""
        with self.tx() as c:
            c.execute(
                "INSERT INTO history (repo_root, ts, kind, agent_id, branch, profile, task, "
                "result, tokens) VALUES (?,?,?,?,?,?,?,?,?)",
                (paths.native(repo_root), time.time(), kind, agent_id, branch, profile, mask(task), mask(result), tokens),
            )
            if agent_id is not None:
                # Nothing when the agent's row is already gone; the first answer stands.
                c.execute(
                    "INSERT OR IGNORE INTO history_owner (agent_id, root_id) "
                    "WITH RECURSIVE up(id, parent_id, depth) AS ("
                    "SELECT id, parent_id, 0 FROM agents WHERE id=? UNION ALL "
                    "SELECT a.id, a.parent_id, up.depth+1 FROM agents a JOIN up ON a.id=up.parent_id "
                    "WHERE up.depth<20) "
                    "SELECT ?, id FROM up ORDER BY depth DESC LIMIT 1", (agent_id, agent_id))
            if mark is not None:
                transcript_path, input_tokens, output_tokens, cache_read_tokens, cache_creation_tokens = mark
                c.execute(
                    "INSERT OR REPLACE INTO history_usage_mark (agent_id, transcript_path, "
                    "input_tokens, output_tokens, cache_read_tokens, cache_creation_tokens) "
                    "VALUES (?,?,?,?,?,?)",
                    (agent_id, transcript_path, input_tokens, output_tokens, cache_read_tokens,
                     cache_creation_tokens),
                )

    def history_after(self, repo_root: str, kind: str, after_id: int) -> list[HistoryEntry]:
        """``repo_root``'s ``kind`` rows newer than ``after_id``, oldest first."""
        rows = self.conn.execute(
            f"SELECT * FROM history WHERE {_same_path('repo_root')} AND kind=? AND id>? ORDER BY id",
            (_path_arg(repo_root), kind, after_id))
        return [_load(HistoryEntry, r) for r in rows]

    def branch_worker_profile(self, repo_root: str, branch: str, before_id: int) -> str | None:
        """The profile of the worker that last reported on ``branch`` before
        history row ``before_id``."""
        row = self.conn.execute(
            f"SELECT profile FROM history WHERE {_same_path('repo_root')} AND branch=? AND kind='worker_result' "
            "AND id<? AND profile IS NOT NULL ORDER BY id DESC LIMIT 1",
            (_path_arg(repo_root), branch, before_id)).fetchone()
        return row["profile"] if row else None

    # -- learned rules (brindle.learned_rules) -------------------------------------

    def learned_rules(self, repo_root: str, status: str | None = None) -> list[LearnedRule]:
        if status:
            rows = self.conn.execute(
                f"SELECT * FROM learned_rules WHERE {_same_path('repo_root')} AND status=? ORDER BY created_at, key",
                (_path_arg(repo_root), status))
        else:
            rows = self.conn.execute(
                f"SELECT * FROM learned_rules WHERE {_same_path('repo_root')} ORDER BY created_at, key",
                (_path_arg(repo_root),))
        return [_load(LearnedRule, r) for r in rows]

    def get_learned_rule(self, repo_root: str, key: str) -> LearnedRule | None:
        row = self.conn.execute(
            f"SELECT * FROM learned_rules WHERE {_same_path('repo_root')} AND key=?",
            (_path_arg(repo_root), key)).fetchone()
        return _load(LearnedRule, row) if row else None

    def save_learned_rule(self, r: LearnedRule) -> None:
        with self.tx() as c:
            # One row per rule: one kept in another spelling of the folder is replaced too.
            c.execute(f"DELETE FROM learned_rules WHERE {_same_path('repo_root')} AND key=?",
                      (_path_arg(r.repo_root), r.key))
            c.execute(
                "INSERT OR REPLACE INTO learned_rules (repo_root, key, profile, title, rule, checks, "
                "findings, branches, status, created_at, decided_at) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                (paths.native(r.repo_root), r.key, r.profile, mask(r.title), mask(r.rule), r.checks, r.findings,
                 r.branches, r.status, r.created_at, r.decided_at))

    def learned_rules_mark(self, repo_root: str) -> int:
        row = self.conn.execute(
            f"SELECT last_id FROM learned_rules_mark WHERE {_same_path('repo_root')}",
            (_path_arg(repo_root),)).fetchone()
        return int(row["last_id"]) if row else 0

    def set_learned_rules_mark(self, repo_root: str, last_id: int) -> None:
        with self.tx() as c:
            c.execute(f"DELETE FROM learned_rules_mark WHERE {_same_path('repo_root')}", (_path_arg(repo_root),))
            c.execute("INSERT OR REPLACE INTO learned_rules_mark (repo_root, last_id) VALUES (?,?)",
                      (paths.native(repo_root), last_id))

    def save_chat_intent(self, org: str, owner: str, request: str, body: dict) -> None:
        with self.tx() as c:
            c.execute("INSERT OR REPLACE INTO chat_decision_intents (org, owner, request, body) VALUES (?,?,?,?)",
                      (org, owner, request, json.dumps(body)))

    def chat_intent(self, org: str, owner: str, request: str) -> dict | None:
        row = self.conn.execute("SELECT body FROM chat_decision_intents WHERE org=? AND owner=? AND request=?",
                                (org, owner, request)).fetchone()
        return json.loads(row["body"]) if row else None

    def claim_chat_intent(self, org: str, owner: str, request: str, body: dict) -> bool:
        """Write ``body`` only if there is no intent for the request yet (never over another's). Whether it was."""
        with self.tx() as c:
            return c.execute("INSERT INTO chat_decision_intents (org, owner, request, body) VALUES (?,?,?,?) "
                             "ON CONFLICT DO NOTHING", (org, owner, request, json.dumps(body))).rowcount > 0

    def drop_unconfirmed_chat_intent(self, org: str, owner: str, request: str, attempt: str | None = None) -> None:
        """Drop the intent no server answer has confirmed: the one ``attempt`` wrote (not another's), or
        with no attempt, whichever is there."""
        with self.tx() as c:
            c.execute("DELETE FROM chat_decision_intents WHERE org=? AND owner=? AND request=? "
                      "AND (? IS NULL OR json_extract(body, '$.attempt')=?) AND json_extract(body, '$.confirmed')=0",
                      (org, owner, request, attempt, attempt))

    def drop_chat_intent(self, org: str, owner: str, request: str) -> None:
        with self.tx() as c:
            c.execute("DELETE FROM chat_decision_intents WHERE org=? AND owner=? AND request=?",
                      (org, owner, request))

    def get_usage_mark(self, agent_id: str) -> sqlite3.Row | None:
        return self.conn.execute(
            "SELECT * FROM history_usage_mark WHERE agent_id=?", (agent_id,)
        ).fetchone()

    def list_history(self, repo_root: str | None = None, kind: str | None = None,
                     limit: int = 50) -> list[HistoryEntry]:
        clauses, args = [], []
        if repo_root:
            clauses.append(_same_path("repo_root"))
            args.append(_path_arg(repo_root))
        if kind:
            clauses.append("kind=?")
            args.append(kind)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        rows = self.conn.execute(
            f"SELECT * FROM history {where} ORDER BY id DESC LIMIT ?", (*args, limit)
        )
        return [_load(HistoryEntry, r) for r in rows]

    @staticmethod
    def _prune_usage_marks(c: sqlite3.Connection) -> None:
        """Drop marks for agents that are gone from ``agents`` *and* have no
        surviving ``history`` row either: nothing will ever read them again.
        Their ``history_owner`` rows go with them. A carried total outlives its
        agent and rows while the session that owns it is still here, and keeps
        that owner and mark with it."""
        c.execute(
            "DELETE FROM history_carried WHERE agent_id NOT IN (SELECT id FROM agents) "
            "AND agent_id IN (SELECT agent_id FROM history_owner WHERE root_id NOT IN (SELECT id FROM agents))"
        )
        for table in ("history_usage_mark", "history_owner"):
            c.execute(
                f"DELETE FROM {table} WHERE agent_id NOT IN (SELECT id FROM agents) "
                "AND agent_id NOT IN (SELECT agent_id FROM history WHERE agent_id IS NOT NULL) "
                "AND agent_id NOT IN (SELECT agent_id FROM history_carried)"
            )

    @staticmethod
    def _find_history_owner(c: sqlite3.Connection, agent_id: str,
                            archived: dict[str, str]) -> str | None:
        """The session an agent with no ``history_owner`` row belonged to: its
        topmost ancestor by parent, tasks' caller or ``archived`` parents, or
        the first owner or event log entry on the way there."""
        current, seen = agent_id, set()
        while current not in seen:
            seen.add(current)
            owned = c.execute(
                "SELECT root_id FROM history_owner WHERE agent_id=? UNION ALL "
                "SELECT root_id FROM events WHERE agent_id=? AND root_id IS NOT NULL LIMIT 1",
                (current, current)).fetchone()
            if owned:
                return owned["root_id"]
            agent = c.execute("SELECT parent_id FROM agents WHERE id=?", (current,)).fetchone()
            parent = agent["parent_id"] if agent else None
            if not parent:
                task = c.execute("SELECT caller_id FROM tasks WHERE agent_id=? AND caller_id IS NOT NULL",
                                 (current,)).fetchone()
                parent = task["caller_id"] if task else archived.get(current)
            if not parent:
                # The top of a chain is the session; an agent nothing knows of has none.
                return current if agent or current != agent_id else None
            current = parent
        return None

    def prune_history(self, repo_root: str, cap: int,
                      archived_parents: Callable[[], dict[str, str]] = dict) -> int:
        """Keep only the ``cap`` newest rows for ``repo_root``, adding the
        tokens of the dropped ones to their agents' carried totals. An agent
        with no recorded owner gets one first (``archived_parents`` is only
        read then); with none to be found, no session counts it and nothing is
        carried. Returns how many were dropped."""
        doomed = (f"{_same_path('repo_root')} AND id NOT IN "
                  f"(SELECT id FROM history WHERE {_same_path('repo_root')} ORDER BY id DESC LIMIT ?)")
        args = (_path_arg(repo_root), _path_arg(repo_root), cap)
        count = "+".join(f"COALESCE(json_extract(tokens, '$.{part}'), 0)"
                         for part in ("input", "output", "cache_read", "cache_creation"))
        with self.tx() as c:
            ownerless = c.execute(
                f"SELECT DISTINCT agent_id FROM history WHERE {doomed} AND agent_id IS NOT NULL "
                "AND tokens IS NOT NULL AND agent_id NOT IN (SELECT agent_id FROM history_owner)", args).fetchall()
            archived = archived_parents() if ownerless else {}
            for row in ownerless:
                if root := self._find_history_owner(c, row["agent_id"], archived):
                    c.execute("INSERT OR IGNORE INTO history_owner (agent_id, root_id) VALUES (?,?)",
                              (row["agent_id"], root))
            # CASE: json_extract raises on text that isn't JSON, which counts as none.
            c.execute(
                "INSERT INTO history_carried (agent_id, tokens) "
                f"SELECT agent_id, SUM(CASE WHEN json_valid(tokens) THEN {count} ELSE 0 END) FROM history "
                f"WHERE {doomed} AND agent_id IN (SELECT agent_id FROM history_owner) "
                "AND tokens IS NOT NULL GROUP BY agent_id "
                "ON CONFLICT(agent_id) DO UPDATE SET tokens=tokens+excluded.tokens", args)
            cur = c.execute(f"DELETE FROM history WHERE {doomed}", args)
            self._prune_usage_marks(c)
            return cur.rowcount

    def prune_usage_marks(self) -> int:
        """Same cleanup as `prune_history`, for callers (like session pruning)
        that delete agents without touching history."""
        with self.tx() as c:
            before = c.execute("SELECT COUNT(*) FROM history_usage_mark").fetchone()[0]
            self._prune_usage_marks(c)
            after = c.execute("SELECT COUNT(*) FROM history_usage_mark").fetchone()[0]
            return before - after

    def history_owned(self, root_id: str) -> set[str]:
        """The agents whose history was written under session ``root_id``, and
        any the short-lived event log still places in it (which covers one
        removed, unarchived, just before owners were recorded)."""
        rows = self.conn.execute(
            "SELECT agent_id FROM history_owner WHERE root_id=? UNION "
            "SELECT agent_id FROM events WHERE root_id=? AND agent_id IS NOT NULL", (root_id, root_id))
        return {r["agent_id"] for r in rows}

    def carried_tokens(self, agent_ids: list[str]) -> int:
        """Tokens of these agents' rows that ``prune_history`` has dropped."""
        total = 0
        for i in range(0, len(agent_ids), 500):
            chunk = agent_ids[i:i + 500]
            total += self.conn.execute(
                f"SELECT COALESCE(SUM(tokens), 0) FROM history_carried WHERE agent_id IN ({','.join('?' * len(chunk))})",
                chunk).fetchone()[0]
        return total

    def history_tokens(self, repo_root: str | None, agent_ids: list[str]) -> dict[str, list[str]]:
        """Tokens JSON for these agents, across all repos when repo_root is None."""
        scope = f"{_same_path('repo_root')} AND " if repo_root is not None else ""
        args = (_path_arg(repo_root),) if repo_root is not None else ()
        out: dict[str, list[str]] = {}
        for i in range(0, len(agent_ids), 500):
            chunk = agent_ids[i:i + 500]
            rows = self.conn.execute(
                f"SELECT agent_id, tokens FROM history WHERE {scope}tokens IS NOT NULL "
                f"AND agent_id IN ({','.join('?' * len(chunk))})", (*args, *chunk))
            for r in rows:
                out.setdefault(r["agent_id"], []).append(r["tokens"])
        return out

    # -- routing decisions (brindle.savings) --------------------------------------

    def add_routing_decision(self, repo_root: str, *, task_id: str | None, agent_id: str | None,
                             weight: str | None, baseline_profile: str, profile: str,
                             learned: bool, prior: bool = False,
                             ts: float | None = None, demoted_from: str | None = None,
                             agent: str | None = None) -> None:
        with self.tx() as c:
            inserted = c.execute(
                "INSERT INTO routing_decisions (repo_root, ts, task_id, agent_id, weight, "
                "baseline_profile, profile, learned, prior, demoted_from) VALUES (?,?,?,?,?,?,?,?,?,?)",
                (paths.native(repo_root), time.time() if ts is None else ts, task_id, agent_id, weight,
                 baseline_profile, profile, int(learned), int(learned and prior), demoted_from),
            )
            if agent is not None:
                c.execute("INSERT INTO routing_decision_agents (decision_id, agent) VALUES (?,?)",
                          (inserted.lastrowid, agent))

    def set_budget_state(self, agent_id: str, state: str | None) -> None:
        with self.tx() as c:
            c.execute("UPDATE routing_decisions SET budget_state=? WHERE agent_id=?", (state, agent_id))

    def set_routing_agent(self, task_id: str, agent_id: str) -> None:
        with self.tx() as c:
            c.execute("UPDATE routing_decisions SET agent_id=? WHERE task_id=?", (agent_id, task_id))
            c.execute("INSERT INTO routing_decision_agents (decision_id, agent) "
                      "SELECT rd.id, r.agent FROM routing_decisions rd "
                      "JOIN agent_roles r ON r.agent_id=rd.agent_id "
                      "WHERE rd.task_id=? AND r.agent IS NOT NULL "
                      "ON CONFLICT(decision_id) DO UPDATE SET agent=excluded.agent", (task_id,))

    def note_routing_outcome(self, agent_id: str, *, review: bool = False, escalated: bool = False,
                             outcome: str | None = None) -> None:
        """Count a review or an escalation; the first outcome recorded sticks."""
        with self.tx() as c:
            c.execute(
                "UPDATE routing_decisions SET review_rounds=review_rounds+?, "
                "escalations=escalations+?, outcome=COALESCE(outcome, ?) WHERE agent_id=?",
                (int(review), int(escalated), outcome, agent_id),
            )

    def routing_decision_for_agent(self, agent_id: str) -> RoutingDecision | None:
        row = self.conn.execute("SELECT rd.*, r.agent FROM routing_decisions rd "
                                "LEFT JOIN routing_decision_agents r ON r.decision_id=rd.id "
                                "WHERE rd.agent_id=? ORDER BY rd.id DESC LIMIT 1",
                                (agent_id,)).fetchone()
        return _load(RoutingDecision, row) if row else None

    def list_routing_decisions(self, repo_root: str | None = None) -> list[RoutingDecision]:
        where, args = ((f"WHERE {_same_path('rd.repo_root')}", (_path_arg(repo_root),))
                       if repo_root else ("", ()))
        rows = self.conn.execute("SELECT rd.*, r.agent FROM routing_decisions rd "
                                 "LEFT JOIN routing_decision_agents r ON r.decision_id=rd.id "
                                 f"{where} ORDER BY rd.id", args)
        return [_load(RoutingDecision, r) for r in rows]

    def unseeded_finished_decisions(self, repo_root: str) -> list[tuple[RoutingDecision, str, str | None]]:
        """Finished (merged or removed_unmerged) decisions of ``repo_root`` not yet sent by
        `brindle learning seed`, each with its task's text and files JSON ('' / None when the
        decision has no task row)."""
        rows = self.conn.execute(
            "SELECT rd.*, r.agent, t.task_text AS _text, t.files AS _files, t.weight AS _tweight "
            "FROM routing_decisions rd LEFT JOIN tasks t ON t.id = rd.task_id "
            "LEFT JOIN routing_decision_agents r ON r.decision_id=rd.id "
            f"WHERE {_same_path('rd.repo_root')} AND rd.seeded_at IS NULL "
            "AND rd.outcome IN ('merged', 'removed_unmerged') ORDER BY rd.id", (_path_arg(repo_root),))
        out = []
        for r in rows:
            d = _load(RoutingDecision, r)
            if d.weight is None:
                d.weight = r["_tweight"]
            out.append((d, r["_text"] or "", r["_files"]))
        return out

    def mark_routing_seeded(self, ids: list[int]) -> None:
        now = time.time()
        with self.tx() as c:
            c.executemany("UPDATE routing_decisions SET seeded_at=? WHERE id=?", [(now, i) for i in ids])

    def mark_agent_seeded(self, agent_id: str) -> None:
        """The live learner path sent ``agent_id``'s terminal record: seeding skips it."""
        with self.tx() as c:
            c.execute("UPDATE routing_decisions SET seeded_at=? WHERE agent_id=? AND seeded_at IS NULL",
                      (time.time(), agent_id))

    def list_routing_decisions_for_live_agents(self) -> list[RoutingDecision]:
        """Return routing decisions for agents that are currently running (not dismissed or done)."""
        rows = self.conn.execute(
            "SELECT rd.*, r.agent FROM routing_decisions rd "
            "LEFT JOIN routing_decision_agents r ON r.decision_id=rd.id "
            "JOIN agents a ON rd.agent_id = a.id "
            "WHERE a.dismissed_at IS NULL AND a.status != 'done' "
            "ORDER BY rd.id"
        )
        return [_load(RoutingDecision, r) for r in rows]

    # -- tasks (brindle.tasks) ---------------------------------------------------

    def _requeue_source(self, old: Task, caller_id: str | None) -> str:
        """Under add_task's write lock, find the last safely cancelled attempt."""
        source = self.get_task(old.id)
        if (source is None or source.state != "cancelled" or source.caller_id != old.caller_id
                or source.repo_root != old.repo_root or source.caller_ws_id != old.caller_ws_id):
            raise ValueError(f"Task {old.id} changed while being requeued.")
        while True:
            if source.agent_id is not None or self.conn.execute(
                "SELECT 1 FROM task_launches WHERE task_id=?", (source.id,)
            ).fetchone():
                raise ValueError(f"Task {source.id} may still have a worker.")
            row = self.conn.execute(
                f"{_TASK_ROWS} JOIN task_requeues r ON r.replacement_id=t.id "
                "WHERE r.original_id=?", (source.id,),
            ).fetchone()
            if row is None:
                return source.id
            source = _load_task(row)
            if source.caller_id != caller_id:
                raise ValueError(f"Task {old.id} was requeued by another caller.")
            if source.state != "cancelled":
                raise AlreadyRequeued(f"Task {old.id} was already requeued as {source.id} ({source.state}).")

    def add_task(self, t: Task, *, replaces: Task | None = None) -> None:
        with self.tx() as c:
            source_id = self._requeue_source(replaces, t.caller_id) if replaces else None
            c.execute(
                "INSERT INTO tasks (id, repo_root, agent_id, caller_id, caller_ws_id, profile, "
                "task_text, mode, isolate, branch, done_when, files, depends_on, state, "
                "created_at, started_at, weight) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (t.id, paths.native(t.repo_root), t.agent_id, t.caller_id, t.caller_ws_id, t.profile,
                 t.task_text, t.mode, int(t.isolate), t.branch, t.done_when, t.files,
                 t.depends_on, t.state, t.created_at, t.started_at, t.weight),
            )
            if source_id is not None:
                c.execute("INSERT INTO task_requeues (original_id, replacement_id) VALUES (?,?)",
                          (source_id, t.id))
                # Transfer only a card still held by the cancelled attempt, before
                # a dispatcher can see the replacement without its plan hold.
                card = c.execute("SELECT p.root_id, p.state FROM plan_tasks l JOIN plans p ON p.id=l.plan_id "
                                 "WHERE l.task_id=?", (source_id,)).fetchone()
                if card:
                    from brindle import autopilot, sessions

                    # A handover leaves historical cards with the old session.
                    if card["state"] in sessions.LIVE_PLAN_STATES:
                        if not t.caller_id or autopilot.root_of(self, t.caller_id) != card["root_id"]:
                            raise ValueError("The plan card belongs to another session.")
                        c.execute("UPDATE plan_tasks SET task_id=? WHERE task_id=?", (t.id, source_id))

    def get_task(self, task_id: str) -> Task | None:
        row = self.conn.execute(f"{_TASK_ROWS} WHERE t.id=?", (task_id,)).fetchone()
        return _load_task(row) if row else None

    def task_owner_open(self, caller_id: str | None, *, include_dismissed: bool = False) -> bool:
        """A standalone task has no caller. An owned task needs its caller and session."""
        return caller_id is None or self.conn.execute(
            "WITH RECURSIVE owners(id, parent_id, dismissed_at) AS ("
            "SELECT id, parent_id, dismissed_at FROM agents WHERE id=? UNION "
            "SELECT a.id, a.parent_id, a.dismissed_at FROM agents a JOIN owners o ON a.id=o.parent_id) "
            "SELECT 1 FROM owners WHERE parent_id IS NULL AND (dismissed_at IS NULL OR ?)",
            (caller_id, include_dismissed),
        ).fetchone() is not None

    # Tasks with no registered worker that an agent, or one below it, queued.
    _UNSTARTED_OWNERS = ("WITH RECURSIVE owners(id) AS (SELECT id FROM agents WHERE id=? UNION "
                         "SELECT a.id FROM agents a JOIN owners o ON a.parent_id=o.id)")
    _UNSTARTED = ("caller_id IN (SELECT id FROM owners) "
                  "AND state IN ('pending','held','unanswered','starting') AND agent_id IS NULL "
                  "AND id NOT IN (SELECT task_id FROM task_launches) "
                  "AND id NOT IN (SELECT task_id FROM task_launch_ends) "
                  "AND id NOT IN (SELECT task_id FROM task_interruptions)")

    def cancel_unstarted_tasks(self, agent_id: str, *, keep_plan_holds: bool = False) -> None:
        """In the close/delete transaction, settle work that has no registered worker."""
        cancelled = self.conn.execute(
            f"{self._UNSTARTED_OWNERS} UPDATE tasks SET state='cancelled' WHERE {self._UNSTARTED} "
            "AND (NOT ? OR id NOT IN (SELECT task_id FROM plan_cancel_holds)) RETURNING id, repo_root",
            (agent_id, keep_plan_holds),
        ).fetchall()
        for task_id, repo_root in cancelled:
            self.conn.execute("DELETE FROM task_worker_consents WHERE task_id=?", (task_id,))
            bus.publish(self, "task.cancelled", repo_root=repo_root, task_id=task_id,
                        reason="its session was closed or removed")

    def list_tasks(self, repo_root: str | None = None, state: str | tuple[str, ...] | None = None,
                   *, unreported_worker: bool = False) -> list[Task]:
        clauses, args = [], []
        if repo_root:
            clauses.append(_same_path("repo_root"))
            args.append(_path_arg(repo_root))
        if state == ():
            return []
        if state:
            states = state if isinstance(state, tuple) else (state,)
            # The queue is polled repeatedly. Seek by stored state first so
            # finished tasks are never visited to check their interruption.
            column = _TASK_STATE if "interrupted" in states else "t.state"
            clauses.append(f"{column} IN ({','.join('?' for _ in states)})")
            args.extend(states)
            if "interrupted" not in states:
                clauses.append("i.task_id IS NULL")
        if unreported_worker:
            clauses.append("EXISTS (SELECT 1 FROM agents a WHERE a.id=t.agent_id AND a.result IS NULL)")
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        rows = self.conn.execute(f"{_TASK_ROWS} {where} ORDER BY created_at", args)
        return [_load_task(r) for r in rows]

    def cancelled_hold(self, task_id: str) -> str | None:
        """The plan a cancel left task ``task_id`` held behind, if any (plan_cancel_holds)."""
        row = self.conn.execute("SELECT plan_id FROM plan_cancel_holds WHERE task_id=?", (task_id,)).fetchone()
        return row["plan_id"] if row else None

    def set_cancelled_hold(self, task_id: str, plan_id: str | None) -> None:
        """Hold task ``task_id`` behind plan ``plan_id``'s cancel, or (None) release it."""
        with self.tx() as c:
            if plan_id is None:
                c.execute("DELETE FROM plan_cancel_holds WHERE task_id=?", (task_id,))
            else:
                c.execute("INSERT OR REPLACE INTO plan_cancel_holds (task_id, plan_id, created_at) VALUES (?,?,?)",
                          (task_id, plan_id, time.time()))

    def update_task(self, task_id: str, **fields: object) -> None:
        if isinstance(fields.get("repo_root"), str):
            fields["repo_root"] = paths.native(fields["repo_root"])
        cols = ", ".join(f"{k}=?" for k in fields)
        with self.tx() as c:
            c.execute(f"UPDATE tasks SET {cols} WHERE id=?", (*fields.values(), task_id))

    def claim_task(self, task_id: str, *, guard: str | None = None) -> bool:
        """Move a pending task to 'starting', atomically: True for the one
        caller that got it, so two sweeps or merges can't both start it.
        A task a plan's end left held for the supervisor (plan_cancel_holds)
        is never claimed here, whatever its caller read before: only the
        supervisor's start_now (claim_forced_task) starts it."""
        with (nullcontext(self.conn) if self.conn.in_transaction else self.tx()) as c:
            claimed = c.execute(
                "UPDATE tasks SET state='starting', started_at=? WHERE id=? AND state='pending'"
                " AND id NOT IN (SELECT task_id FROM plan_cancel_holds)", (time.time(), task_id)
            ).rowcount == 1
            if claimed and guard is not None:
                c.execute("INSERT INTO task_start_guards (task_id, token) VALUES (?,?)", (task_id, guard))
            return claimed

    def release_start_guard(self, token: str) -> None:
        """Forget a token once its lock file is gone, unless its claim is still current."""
        with self.tx() as c:
            c.execute("DELETE FROM task_start_guards WHERE token=? AND task_id IS NULL", (token,))

    def interrupt_start(self, c: sqlite3.Connection, task_id: str) -> None:
        """Under the write lock: ``task_id``'s launch is over, and a worker may be running."""
        c.execute("INSERT INTO task_interruptions (task_id, forced) SELECT id, forced FROM tasks WHERE id=?",
                  (task_id,))
        c.execute("UPDATE tasks SET forced=NULL WHERE id=?", (task_id,))
        c.execute("UPDATE task_start_guards SET task_id=NULL WHERE task_id=?", (task_id,))

    def _recover_start(self, token: str, forced: bool) -> Task | None:
        with (nullcontext(self.conn) if self.conn.in_transaction else self.tx()) as c:
            row = c.execute(
                "SELECT t.id, t.agent_id FROM tasks t JOIN task_start_guards g ON g.task_id=t.id "
                "WHERE g.token=? AND t.state='starting' AND COALESCE(t.forced,0)=?", (token, forced)
            ).fetchone()
            if row is None:
                return None
            if row["agent_id"] is not None:
                c.execute("UPDATE tasks SET state='started' WHERE id=?", (row["id"],))
                return None
            self.interrupt_start(c, row["id"])
            return self.get_task(row["id"])

    def recover_guarded_start(self, token: str) -> Task | None:
        """With this token locked, settle only its own still-current claim."""
        return self._recover_start(token, False)

    def claim_forced_task(self, task_id: str, *, guarded: bool = False) -> bool:
        """Move a pending task to 'starting' and mark it ``forced`` (a
        supervisor starts it despite the load), unless another forced task is
        'starting': one statement, so of two processes racing for the single
        forced-start slot only one wins. ``forced`` is its own column: no
        write of the waiting reason can erase it. Only the holder of the
        database's forced-start lock may set guarded."""
        with (nullcontext(self.conn) if self.conn.in_transaction else self.tx()) as c:
            claimed = c.execute(
                "UPDATE tasks SET state='starting', forced=1, started_at=? WHERE id=? AND state='pending' "
                "AND NOT EXISTS (SELECT 1 FROM tasks WHERE state='starting' AND forced=1)",
                (time.time(), task_id),
            ).rowcount == 1
            if claimed and guarded:
                # Every forced start has this one token; the last one's row is still there, its claim over.
                c.execute("INSERT OR REPLACE INTO task_start_guards (task_id, token) VALUES (?, 'forced')", (task_id,))
            return claimed

    def recover_forced_start(self) -> Task | None:
        """Only under the database's exclusive forced-start lock. A previous
        launcher vanished at an unknown point. Retain its evidence and never
        dispatch it again. Return only a newly interrupted task for notification."""
        return self._recover_start("forced", True)

    def release_failed_start(self, task_id: str, *, forced: bool = False) -> str | None:
        """Return the state written, or None if the claim was already gone.
        Return a failed claim to pending only if no worker could have
        launched. A delegate may raise after registering its worker but
        before returning its id. Never guess which worker belongs to it."""
        with self.tx() as c:
            row = c.execute(
                "SELECT agent_id FROM tasks "
                "WHERE id=? AND state='starting' AND COALESCE(forced, 0)=? "
                "AND id NOT IN (SELECT task_id FROM task_interruptions)", (task_id, forced)
            ).fetchone()
            if row is None:
                return None
            if row["agent_id"] is not None:
                c.execute("UPDATE tasks SET state='started' WHERE id=?", (task_id,))
                return "started"
            # A worker deleted meanwhile was stopped on purpose: its task is settled, not started again.
            if c.execute("SELECT 1 FROM task_launches WHERE task_id=? UNION ALL "
                         "SELECT 1 FROM task_launch_ends WHERE task_id=?", (task_id, task_id)).fetchone():
                self.interrupt_start(c, task_id)
                return "interrupted"
            c.execute("UPDATE tasks SET state='pending', forced=NULL, started_at=NULL WHERE id=?", (task_id,))
            return "pending"

    def merge_worker_tasks(self, repo_root: str, agent_id: str) -> None:
        """A confirmed merge also completes a launch interrupted after registration."""
        repo = _same_path("repo_root")
        root = _path_arg(repo_root)
        with self.tx() as c:
            # Finish the missing link first so task_launch_finished consumes the registration.
            c.execute(
                f"UPDATE tasks SET state='started', agent_id=? WHERE {repo} "
                f"AND {_INTERRUPTED} AND agent_id IS NULL "
                "AND id=(SELECT task_id FROM task_launches WHERE agent_id=?)",
                (agent_id, root, agent_id),
            )
            c.execute(
                f"UPDATE tasks SET state='merged' WHERE {repo} AND state='started' AND agent_id=?",
                (root, agent_id),
            )

    def record_launch_landing(self, agent_id: str, landed: bool | None) -> None:
        """Whether the work of a worker its task doesn't name yet is in its
        base, for when the worker is deleted: the launch then ends merged, or
        (None: git can't tell) stays interrupted for its caller to settle."""
        with self.tx() as c:
            c.execute("DELETE FROM task_launch_ends WHERE agent_id=? AND merged<0", (agent_id,))
            if landed is not False:
                c.execute("INSERT OR IGNORE INTO task_launch_ends (task_id, agent_id, merged) "
                          "SELECT task_id, agent_id, ? FROM task_launches WHERE agent_id=?",
                          (1 if landed else -1, agent_id))

    def abandon_unknown_launch(self, task_id: str) -> None:
        """``task_id``'s caller gives up on it: its deleted worker's work,
        which may have merged (record_launch_landing), counts as unmerged."""
        with self.tx() as c:
            c.execute("UPDATE task_launch_ends SET merged=0 WHERE task_id=? AND merged<0 "
                      "AND task_id NOT IN (SELECT task_id FROM task_launches)", (task_id,))

    def ended_launches(self) -> list[tuple[Task, str, bool]]:
        """(task, worker, whether its work had merged) of each launch whose
        registered worker is deleted or its work landed, left out while its
        launcher is at work: interrupted, or recorded as started with that
        worker. One that may have merged (record_launch_landing) is its
        caller's to settle, and unmerged once there is no caller."""
        rows = self.conn.execute(
            "SELECT e.* FROM task_launch_ends e JOIN tasks t ON t.id=e.task_id "
            "LEFT JOIN task_interruptions i ON i.task_id=t.id "
            "WHERE (i.task_id IS NOT NULL OR (t.state='started' AND t.agent_id=e.agent_id)) "
            "AND (e.merged>=0 OR NOT (EXISTS (SELECT 1 FROM agents WHERE id=t.caller_id) "
            "OR EXISTS (SELECT 1 FROM task_launches WHERE task_id=t.id)))").fetchall()
        return [(t, r["agent_id"], r["merged"] > 0) for r in rows if (t := self.get_task(r["task_id"]))]

    def settle_ended_launch(self, task_id: str, worker_id: str, merged: bool) -> bool:
        """Finish ``task_id``, whose only worker ``worker_id`` is deleted or
        landed: True for the one caller that did. Cancelled, it names no
        worker, so it can be requeued."""
        with self.tx() as c:
            settled = c.execute(
                "UPDATE tasks SET state=?, agent_id=? WHERE id=? "
                f"AND (({_INTERRUPTED}) OR (state='started' AND agent_id=?)) "
                "AND id IN (SELECT task_id FROM task_launch_ends WHERE agent_id=?)",
                ("merged" if merged else "cancelled", worker_id if merged else None, task_id, worker_id, worker_id),
            ).rowcount == 1
            if settled:
                c.execute("DELETE FROM task_launches WHERE task_id=?", (task_id,))
            return settled

    def cancel_interrupted_task(self, task: Task) -> bool:
        """Only abandon the same owner's interrupted claim if no worker
        could belong to it. Missing workspace evidence is ambiguous too."""
        with self.tx() as c:
            return c.execute(
                f"UPDATE tasks SET state='cancelled' WHERE id=? AND {_INTERRUPTED} "
                "AND caller_id IS ? AND repo_root=? AND agent_id IS NULL "
                "AND NOT EXISTS (SELECT 1 FROM task_launches WHERE task_id=tasks.id) "
                "AND NOT EXISTS (SELECT 1 FROM task_launch_ends WHERE task_id=tasks.id) AND NOT EXISTS ("
                "SELECT 1 FROM agents a LEFT JOIN workspaces w ON w.id=a.workspace_id "
                "WHERE a.parent_id IS tasks.caller_id AND a.created_at>=COALESCE(tasks.started_at, tasks.created_at) "
                f"AND (w.id IS NULL OR {_same_path('w.repo_root')}) "
                "AND a.mode IN ('assign','handoff','handoff_detached') "
                "AND NOT EXISTS (SELECT 1 FROM tasks linked WHERE linked.agent_id=a.id) "
                "AND NOT EXISTS (SELECT 1 FROM task_launches WHERE agent_id=a.id))",
                (task.id, task.caller_id, task.repo_root, _path_arg(task.repo_root)),  # spelling-ok: task row's own value
            ).rowcount == 1

    def count_forced_tasks(self) -> int:
        """How many workers a supervisor started despite the load."""
        return self.conn.execute("SELECT (SELECT COUNT(*) FROM tasks WHERE forced=1) + "
                                 "(SELECT COUNT(*) FROM task_interruptions WHERE forced=1)").fetchone()[0]

    def set_task_waiting(self, task_id: str, why: str, since: float) -> bool:
        """Record why pending task ``task_id`` waits for room (and when it
        began, kept once set), only while it is still pending: False when it
        was claimed, cancelled, started or held for consent meanwhile."""
        with self.tx() as c:
            return c.execute(
                "UPDATE tasks SET waiting=?, waiting_since=COALESCE(waiting_since, ?) "
                "WHERE id=? AND state='pending' AND NOT EXISTS "
                "(SELECT 1 FROM task_worker_consents WHERE task_id=tasks.id)", (why, since, task_id),
            ).rowcount == 1

    def claim_wait_note(self, task_id: str, at: float) -> bool:
        """Atomically mark that the long-wait note of pending task ``task_id``
        is being sent: only the one sweep that wins may send it, once."""
        with self.tx() as c:
            return c.execute(
                "INSERT OR IGNORE INTO task_notes (task_id, kind, noted) "
                "SELECT id, 'wait', ? FROM tasks WHERE id=? AND state='pending'",
                (at, task_id)).rowcount == 1

    def release_wait_note(self, task_id: str, at: float) -> None:
        """Undo ``claim_wait_note`` when the note couldn't be sent."""
        with self.tx() as c:
            c.execute("DELETE FROM task_notes WHERE task_id=? AND kind='wait' AND noted=?",
                      (task_id, at))

    def get_reported_spend(self, agent_id: str) -> float:
        row = self.conn.execute("SELECT reported_usd FROM agent_reported_spend WHERE agent_id=?", (agent_id,)).fetchone()
        return float(row[0]) if row else 0.0

    def set_reported_spend(self, agent_id: str, reported_usd: float) -> None:
        with self.tx() as c:
            c.execute(
                "INSERT INTO agent_reported_spend (agent_id, reported_usd, updated_at) VALUES (?, ?, ?) "
                "ON CONFLICT(agent_id) DO UPDATE SET reported_usd=excluded.reported_usd, updated_at=excluded.updated_at",
                (agent_id, reported_usd, time.time())
            )

    # -- plan drafts and versions (docs/design/plan-versions.md) --------------------------

    def migrate_plan_versions(self) -> None:
        """Create plan_versions and the new plans / plan_revisions columns, and give every
        existing plan its versions: an approved plan one ``building`` version at its approved
        revision (decision.rev), an open plan whose shared copy is frozen one ``asking``
        version at that revision, every other open plan a draft and no version.

        plans.library_doc_id marks the move as made: it is added in the same transaction
        as the versions, so it runs once, and wholly or not at all."""
        def has(c: sqlite3.Connection, table: str, col: str) -> bool:
            return col in {r["name"] for r in c.execute(f"PRAGMA table_info({table})")}

        if has(self.conn, "plans", "library_doc_id"):
            return
        with self.tx() as c:
            if has(c, "plans", "library_doc_id"):
                return      # another process opening at the same time made it
            c.execute("ALTER TABLE plans ADD COLUMN library_doc_id TEXT")
            if not has(c, "plan_revisions", "discarded_at"):
                c.execute("ALTER TABLE plan_revisions ADD COLUMN discarded_at REAL")
            c.execute("UPDATE plans SET library_doc_id=(SELECT doc_id FROM plan_shares WHERE plan_id=plans.id)")
            insert = ("INSERT OR IGNORE INTO plan_versions (plan_id, version, rev, state, asked_by, asked_at,"
                      " approved_at, built_at, library_rev) VALUES (?,1,?,?,?,?,?,?,?)")
            for p in c.execute("SELECT id, rev, decision, updated_at FROM plans WHERE state='approved'").fetchall():
                decision = json.loads(p["decision"] or "{}")
                at = decision.get("at", p["updated_at"])     # one approval was asking, approving and building
                c.execute(insert, (p["id"], decision.get("rev", p["rev"]), "building", "person", at, at, at, None))
            for p in c.execute(
                    "SELECT p.id, p.rev, p.updated_at, s.doc_id, s.review FROM plans p"
                    " JOIN plan_shares s ON s.plan_id=p.id WHERE p.state IN ('open','redirected')").fetchall():
                draft = json.loads(p["review"] or "{}").get("draft")
                frozen = draft.get("frozen") if isinstance(draft, dict) else None
                if type(frozen) is not int:
                    continue
                local = c.execute("SELECT MAX(local_rev) FROM plan_share_revs WHERE plan_id=? AND doc_id=?"
                                  " AND remote_rev=?", (p["id"], p["doc_id"], frozen)).fetchone()[0]
                asked = c.execute("SELECT actor, at FROM plan_history_events WHERE plan_id=? AND event_key=?",
                                  (p["id"], f"freeze:{frozen}")).fetchone()
                by, at = (asked["actor"], asked["at"]) if asked else ("person", p["updated_at"])
                c.execute(insert, (p["id"], p["rev"] if local is None else local, "asking", by, at, None, None,
                                   frozen))

    def migrate_automatic_shipped(self) -> None:
        """A version stored ``shipped`` was put there by a goal's completion audit, which no
        longer ships anything: it is building again. Adding plan_versions.shipped_at (when a
        person marks one shipped) marks the move as made, so it runs once."""
        def made(c: sqlite3.Connection) -> bool:
            return "shipped_at" in {r["name"] for r in c.execute("PRAGMA table_info(plan_versions)")}

        if made(self.conn):
            return
        with self.tx() as c:
            if made(c):
                return      # another process opening at the same time made it
            c.execute("ALTER TABLE plan_versions ADD COLUMN shipped_at REAL")
            c.execute("UPDATE plan_versions SET state='building' WHERE state='shipped'")

    def migrate_reviewed_drafts(self) -> None:
        """Add plan_shares.reviewers_wanted (reviewers named while the plan is a quiet draft,
        asked when the person asks for approval) and give every open plan that is shared, in
        review (reviewers listed, or review_asked) and has no version yet version 1, ``asking``,
        at its current revision: a draft is quiet, and a review already under way must not
        silently drop its pending sign-offs. The new column marks the move as made."""
        if "reviewers_wanted" in {r["name"] for r in self.conn.execute("PRAGMA table_info(plan_shares)")}:
            return
        with self.tx() as c:
            if "reviewers_wanted" in {r["name"] for r in c.execute("PRAGMA table_info(plan_shares)")}:
                return      # another process opening at the same time made it
            c.execute("ALTER TABLE plan_shares ADD COLUMN reviewers_wanted TEXT")
            for p in c.execute(
                    "SELECT p.id, p.rev, p.updated_at, s.local_rev, s.remote_rev, s.review, s.review_asked"
                    " FROM plans p JOIN plan_shares s ON s.plan_id=p.id WHERE p.state IN ('open','redirected')"
                    " AND s.doc_id IS NOT NULL AND NOT EXISTS (SELECT 1 FROM plan_versions v WHERE v.plan_id=p.id)"
                    ).fetchall():
                reviewers = json.loads(p["review"] or "{}").get("reviewers")
                if not p["review_asked"] and not (isinstance(reviewers, list) and reviewers):
                    continue
                c.execute("INSERT OR IGNORE INTO plan_versions (plan_id, version, rev, state, asked_by, asked_at,"
                          " library_rev) VALUES (?,1,?,'asking','person',?,?)",
                          (p["id"], p["rev"], p["updated_at"], p["remote_rev"] if p["local_rev"] == p["rev"] else None))

    def plan_versions(self, plan_id: str) -> list[dict]:
        """The plan's versions, oldest first: ``{version, rev, state, asked_at, asked_by,
        approved_at, built_at, paused_at, archived_at, library_rev, as_built_commit, as_built_by}``."""
        return [dict(r) for r in self.conn.execute(
            "SELECT version, rev, state, asked_at, asked_by, approved_at, built_at, paused_at, archived_at,"
            " library_rev, as_built_commit, as_built_by FROM plan_versions WHERE plan_id=? ORDER BY version", (plan_id,))]

    def latest_plan_version(self, plan_id: str) -> dict | None:
        """The plan's newest version (a plan_versions row as plan_versions gives it), or
        None before the first ask."""
        versions = self.plan_versions(plan_id)
        return versions[-1] if versions else None

    def next_plan_rev(self, c: sqlite3.Connection, plan_id: str) -> int:
        """The number of the plan's next revision: MAX(rev)+1 over plan_revisions, discarded
        revisions included, so a draft opened after a discard never reuses a number. A plan
        from before revisions were kept has its current one only on its plans row, so that
        counts too."""
        return c.execute(
            "SELECT 1 + MAX(COALESCE((SELECT MAX(rev) FROM plan_revisions WHERE plan_id=?), 0),"
            " COALESCE((SELECT rev FROM plans WHERE id=?), 0))", (plan_id, plan_id)).fetchone()[0]
