"""What needs a person across a repo's sessions: the "needs you" rules the
sidebar uses, plus plans, proposed checks, failed merges, PRs brindle
prepared for approval, cloud logins, permission requests and org notices as
``InboxItemDTO`` rows.

A permission request is answered from the app (``answer_permission``) only
while brindle's hook holds it (agents._hold_for_app), for its answer window.
A request already at the CLI's own prompt is an item too, to answer in the
agent's terminal: brindle never types an answer into that prompt, since the
screen can't show reliably which request it is."""

from __future__ import annotations

import dataclasses
import hashlib
import json
import logging
import os
import re
import time
import uuid
from collections import defaultdict
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from enum import Enum
from pathlib import Path

from brindle import (agents, autopilot, bus, git, identity_lock, inbox_github, inbox_related, inbox_team, jobs,
                     knowledge, limit_report, paths, permission_routing, permissions, pidctl, pipeline, prompt_answer,
                     provider_health, provider_switch, session_sync, sessions, tmux, signin_pause,
                     status_cache, view, worker_prompts)
from brindle.config import load_repo_config
from brindle.daemon.holds import HOLDS, LEASE_SECONDS
from brindle.db import DB, Agent, Workspace, request_subagent
from brindle.profiles import ProfileError
from brindle.providers import get_provider
from brindle.service.dto import (
    ChatInboxDTO,
    InboxActionDTO,
    InboxChoiceDTO,
    InboxItemDTO,
    InboxRelatedDTO,
    MediaDraftDTO,
    MediaOfferDTO,
    MediaStoryDTO,
    PermissionChoiceDTO,
    PermissionDTO,
    PlanOfferDTO,
    PlanOfferMilestoneDTO,
    PreflightActionDTO,
    PreflightItemDTO,
    WaitingApprovalDTO,
)
from brindle.service.errors import ServiceError

log = logging.getLogger(__name__)

WORKERS = ("assign", "handoff")
CHOICES = ("allow_once", "allow_always", "deny")
RELEASE = "terminal"     # the person's "answer in the terminal instead": the hold ends now
# Whether a CLI draws its own permission prompt while brindle's hook holds
# the request (PermissionDTO.terminal_prompt_visible). Claude Code 2.1.304, in
# a real pane: yes, the prompt shows while its PermissionRequest hook runs, and
# answering there runs the tool at once (its PostToolUse then ends the hold).
# Not for a subagent's request (2.1.318): its prompt comes only once the hold ends.
# Native workers and agy under agy_approvals "brindle" have no prompt at all.
# Codex 0.162.1: no. It awaits its PermissionRequest hooks before it asks
# (codex-rs core/src/tools/approvals.rs, "Approval precedence is: 1. Hooks"),
# so its pane reads "Running hook" while held and its prompt comes only once
# the hold ends (app/docs/permission-e2e.md); an interrupted turn kills the hook.
TERMINAL_PROMPT_VISIBLE: dict[str, bool] = {"claude": True, "codex": False, "native": False, "antigravity": False}
# Providers whose own prompt takes a request once the hold ends; for the rest
# (no prompt of their own) it is refused then.
PROMPT_AFTER_HOLD = ("claude", "codex")
BOX = re.compile(r"^[\s│┃╭╮╰╯─━]+|[\s│┃╭╮╰╯─━]+$")
# Why a request at the CLI's own prompt goes to the agent's terminal (PermissionDTO.terminal).
TERMINAL = "it is at the CLI's own prompt now: answer it in the agent's terminal"
WORDING_LINES = 12       # of a prompt, shown to the person
STEP_SECONDS = 0.2       # between looks at the hook
CONFIRM_SECONDS = 5.0    # for the hook to take the answer
# Why a failed agent waits on the person (Agent.failed_why). Only an auth
# failure asks for a sign-in; a cause brindle didn't keep (an agent failed
# before it did) isn't taken for one.
FAILED = {"auth": "credentials need attention",
          "model": "failed: its model isn't available on this route",
          "delivery": "failed: its brief wasn't delivered; check its pane and restart it",
          # A3: a session for a work request whose restricted preset left the permission store
          # (pro.session_log.stop_without_preset); the request is failed on the server.
          "preset": "stopped: its restricted preset is missing"}
FAILED_UNKNOWN = "failed: check its pane and restart it"
# The card of a session brindle stopped itself (autopilot.need_user without ``ask``, the audit cap,
# a usage limit). It can't be dismissed: the session would stay blocked with nothing saying so.
PAUSED = "paused"


def awaiting_review(agent: dict, ws: dict) -> str | None:
    """How a worker that reported and hasn't been approved yet reads, or None."""
    if (agent.get("mode") in WORKERS and agent.get("reported")
            and agent["status"] not in ("processing", "starting")):
        state = ws.get("review_state")   # where it is in review (pipeline.review_state)
        if state and not state.startswith("approved"):
            return state
        return {"approved": None, "changes": "changes requested"}.get(ws.get("review"), "to review")
    return None


def needs_you(agent: dict, ws: dict) -> str | None:
    """Why a person must act on ``agent``'s row, or None: it is waiting on a
    prompt or dialog that isn't still brindle's to decide (``deciding``,
    permission_routing.being_decided), it is a supervisor with an open
    need_user question, or it is a worker awaiting review in a session
    without autopilot (with autopilot on, the supervisor reviews it)."""
    if agent["status"] == "waiting" and not agent.get("waiting_on") and not agent.get("deciding"):
        return "needs you"
    if agent["status"] == "failed":
        if (agent.get("failed_why") or "").startswith("review: "):
            return agent["failed_why"].removeprefix("review: ")
        return FAILED.get(agent.get("failed_why"), FAILED_UNKNOWN)
    if ws.get("asking") == agent["id"]:
        return "has a question"
    state = ws.get("review_state") or ""
    if state == pipeline.MERGE_WITH_SUPERVISOR:
        return None
    if not ws.get("autopilot") or state.startswith(("needs you:", "merge failed:")):
        return awaiting_review(agent, ws)
    return None


def summary(snap: list[dict]) -> str:
    agents_ = [a for ws in snap for a in ws["agents"]]
    waiting = sum(bool(needs_you(a, ws)) for ws in snap for a in ws["agents"])
    busy = sum(a["status"] in ("processing", "starting") or bool(a.get("deciding")) for a in agents_)
    parts = []
    if waiting:
        parts.append(f"{waiting} need{'s' * (waiting == 1)} you")
    if busy:
        parts.append(f"{busy} working")
    if not parts:
        parts.append("all quiet")
    return " · ".join(parts)


def _kind(agent: dict, ws: dict, reason: str) -> str:
    if agent["status"] == "waiting":
        return "waiting"
    if agent["status"] == "failed":
        return "credentials" if agent.get("failed_why") == "auth" else "failed"
    if ws.get("asking") == agent["id"]:
        return "question"
    return "merge_failed" if reason.startswith("merge failed") else "review"


def _org_notices(org_id: str | None = None) -> list[InboxItemDTO]:
    from brindle.pro import status

    try:
        notices = status.inbox_notices(status.load(org_id) if org_id else status.load())
    except Exception:  # noqa: BLE001 - notices are an extra: never break the inbox
        return []
    return [InboxItemDTO(kind="org_notice", reason=n["text"], detail=n["from_role"], notice_id=n["id"],
                         from_name=n.get("from_name"))
            for n in notices]


ORG_BLOCK_WINDOW = 24 * 3600


def _org_blocks(db: DB, repo_root: str | None, now: float | None = None) -> list[InboxItemDTO]:
    """One calm notice per org Block that stopped an agent in the last day
    (permission_asks), however many requests it stopped: "Blocked by <org>
    policy: <reason>", the first line of the agent's denial."""
    from brindle.permission_asks import recent_denials
    from brindle.permission_grants import ORG_BLOCKED

    since = (time.time() if now is None else now) - ORG_BLOCK_WINDOW
    counts: dict[str, int] = {}
    for reason, count in recent_denials(db, since, repo_root, ORG_BLOCKED):
        head = reason.split("\n", 1)[0]
        counts[head] = counts.get(head, 0) + count
    return [InboxItemDTO(kind="org_blocked", reason=head,
                         detail=f"{n} request{'s' if n != 1 else ''} stopped today. Agents were told to work around it.")
            for head, n in counts.items()]


def _setup_items() -> list[InboxItemDTO]:
    """Setup problems the app can repair itself (a ``fix`` names the repair).
    The hook's trust only when a person turned the hook off: the rest of what
    happens to that trust is brindle's to put right (codex_hook.keep_trusted)."""
    from brindle import codex_hook

    try:
        state = codex_hook.status()
    except Exception:  # noqa: BLE001 - an extra: never break the inbox
        return []
    if state != codex_hook.REMOVED:
        return []
    return [InboxItemDTO(kind="setup", fix="codex_hook_trust",
                         reason="brindle's permission hook is turned off in Codex",
                         action=InboxActionDTO(method="POST", path="/v1/setup/codex-hook"))]


def _worker_consents(db: DB, repo_root: str | None) -> list[InboxItemDTO]:
    from brindle import preflight, providers, tasks

    out = {}
    for row in tasks.worker_consents(db, repo_root):
        item = json.loads(row["item"])
        if item["id"] == preflight.CLAUDE_ONBOARDING and providers.claude_onboarded():
            continue
        root = autopilot.root_of(db, row["caller_id"]) if row["caller_id"] else None
        key = (root, json.dumps(item["action"]["body"], sort_keys=True))
        item["action"]["body"]["task_id"] = row["id"]
        out[key] = InboxItemDTO(kind="setup", reason=item["title"], root_id=root, preflight=item)
    return list(out.values())


def _sign_in(provider: str) -> InboxActionDTO | None:
    """The provider CLI's own sign-in the app can start (routes_actions.provider_login)."""
    from brindle.pro.team_policy import CLI_NAMES

    return InboxActionDTO(method="POST", path=f"/v1/providers/{provider}/login") if provider in CLI_NAMES else None


def _opened_pr(db: DB, root_id: str, branch: str, path: str, base: str | None = None, *,
               strict: bool = False) -> tuple[str, dict | None]:
    """HEAD and the open PR (``{number, title, url}``), preferring the one
    brindle recorded for this branch."""
    from brindle.daemon import session_review

    try:
        head = git.head(path)       # from the git files: every Inbox read asks, for every session
        opened = (session_review.open_pr_for_head(db, head, path, root_id)
                  if session_review.head_has_session_work(path, base, head) else None)     # yes when git can't say: the card shows then
    except (git.GitError, OSError):
        if strict:
            raise
        head, opened = "", None  # An unavailable checkout must not break the rest of the inbox.
    head_missed = opened == {} or session_review.head_pr_known_none(head, path)
    url = session_review.recorded_open_pr_url(db, root_id, branch, head_missed=head_missed)
    if opened and opened["url"] == url:
        return head, opened
    if url and (number := re.search(r"/pull/(\d+)$", url)):
        prep = db.conn.execute("SELECT title FROM session_pr_prep WHERE root_id = ? AND branch = ?",
                               (root_id, branch)).fetchone()
        return head, {"url": url, "number": number.group(1), "title": (prep["title"] if prep else "") or ""}
    return head, opened or None


def _pr_generation(db: DB, source: str, state: str | None, *, failure_only: bool = False) -> int:
    """Keep the last conclusive verdict. For open PRs only a new failure advances the card."""
    saved = db.conn.execute("SELECT state, generation FROM inbox_pr_states WHERE source = ?", (source,)).fetchone()
    if saved and (state is None or saved["state"] == state):
        return saved["generation"]
    # The reader sees the saved verdict. A transition must be recorded on the
    # writer so later Inbox reads can tell when a passed PR fails again.
    changed = db.writer.conn.execute(
        "INSERT INTO inbox_pr_states (source, state, generation) VALUES (?, ?, 1)"
        " ON CONFLICT(source) DO UPDATE SET"
        " state = CASE WHEN excluded.state = 'unknown' THEN inbox_pr_states.state ELSE excluded.state END,"
        " generation = inbox_pr_states.generation + (excluded.state != 'unknown'"
        " AND inbox_pr_states.state != excluded.state"
        " AND (NOT ? OR (inbox_pr_states.state = 'passed' AND excluded.state = 'failed')))"
        " RETURNING generation", (source, state or "unknown", failure_only)).fetchone()
    return changed["generation"]


def _pr_problem(db: DB, root_id: str, branch: str, opened: dict | None) -> tuple[str, str, str | None] | None:
    from brindle.daemon import session_review

    recorded = db.conn.execute("SELECT url, pushed_sha FROM session_prs WHERE root_id = ? AND branch = ?"
                               " AND url IS NOT NULL AND merged_at IS NULL", (root_id, branch)).fetchone()
    # A local fix can move HEAD beyond the PR: its failure still needs attention.
    urls = dict.fromkeys([r["url"] for r in (recorded, opened) if r])
    for url in urls:
        if problem := session_review.pr_problem(db, root_id, url):
            detail, sha = problem
            if sha is None and recorded and recorded["url"] == url:
                sha = recorded["pushed_sha"]
            return url, detail, sha
    return None


def dismiss_marker(db: DB, root_id: str, home: Workspace, request_id: str | None = None) -> str | None:
    link = {"agent_id": root_id, "root_id": root_id, "workspace_id": home.id}
    for item in _pr_items(db, root_id, home.branch, home, link):
        if request_id is None or item.request_id == request_id:
            return _dismiss_key(item)
    return None


def _pr_facts(home: Workspace, sha: str | None, state: str | None) -> dict:
    count = None
    if sha and home.base_branch:
        try:
            base = git.base_ref(home.path, home.base_branch)
            refs = git.resolve(home.path, base, sha)
            if refs:
                mb = git.out_once(["merge-base", *refs], home.path)
                changed = git.out_once(["diff", "--name-only", "-z", mb, refs[1]], home.path, raw=True)
                count = len([p for p in changed.split("\0") if p])
        except (git.GitError, OSError):
            pass  # Missing refs leave the count unknown, without hiding the row.
    return {"file_count": count, "checks_state": state}


def _legacy_pr_dismissed(marker: str | None, item: InboxItemDTO, generation: int, prep_sha: str | None,
                         *, first_pr: bool) -> bool:
    if not marker:
        return False
    if item.kind == "pr_opened":
        return marker.endswith(f"|{item.url}")
    if generation != 1:
        return False  # A conclusive transition supersedes the old dismissal.
    if item.kind == "pr_ready":
        # Before any PR opened, a plain commit marker belongs to this preparation.
        return marker == prep_sha or (first_pr and not marker.startswith("[") and "|" not in marker)
    try:
        old = json.loads(marker)
    except ValueError:
        return False
    if not isinstance(old, list) or len(old) != 4 or old[0] != "failed":
        return False
    return old[2] == item.url if item.url else not str(old[2]).startswith(("https://", "http://"))


def _pr_items(db: DB, root_id: str, branch: str, home: Workspace, link: dict, *,
              strict: bool = False) -> list[InboxItemDTO]:
    """The session's PR as brindle prepared it (routes_actions.prepare_pr),
    until the person opens it: ready for their approval, or its checks failed.
    An open PR already holding the session's HEAD (a supervisor's own
    ``gh pr create``, from any branch name) is a ``pr_opened`` item instead.
    Nothing while its PR has merged, until the branch has commits for its next."""
    from brindle.daemon import session_review

    head, opened = _opened_pr(db, root_id, branch, home.path, home.base_branch, strict=strict)
    declined = db.conn.execute("SELECT sha FROM session_pr_declined WHERE root_id = ? AND branch = ?",
                               (root_id, branch)).fetchone()
    problem = _pr_problem(db, root_id, branch, opened)
    url = problem[0] if problem else opened["url"] if opened else None
    generation = 0
    prep_sha = None
    prior = None
    if url:
        live = session_review.session_pr_state(db, root_id, url) or {}
        checks = {"ready": "passed", "failed": "failed", "ci": "running"}.get(live.get("state"))
        source = json.dumps([url])
        verdict = checks if checks in ("passed", "failed") else None
        # The forge can report every check passing while mergeability is unknown or conflicting.
        if checks is None and live.get("total") and live.get("done") == live["total"]:
            verdict = "passed"
        if verdict or problem:
            generation = _pr_generation(db, source, verdict, failure_only=True)
        if problem:
            _, detail, sha = problem
            # The desktop uses generation 1 to carry over notifications saved by URL.
            item = InboxItemDTO(kind="pr_failed", reason="PR needs attention", detail=detail, url=url,
                                title=(opened or {}).get("title") or None,
                                pr_head_sha=sha, request_id=f"{source}:{generation}", **link)
        else:
            item = InboxItemDTO(kind="pr_opened", reason="PR opened", url=url, request_id=source, **link,
                                detail=f"#{opened.get('number')} {opened.get('title') or ''}".strip())
    else:
        prep = db.conn.execute(
            "SELECT sha, state, title, check_cmd, output FROM session_pr_prep WHERE root_id = ? AND branch = ?"
            " AND sha = ? AND state IN ('passed', 'failed')", (root_id, branch, head or None)).fetchone()
        if not prep:
            return []
        prior = db.conn.execute("SELECT opened_at, pushed_sha, merged_at, forge_head_sha, local_head_sha FROM session_prs"
                                " LEFT JOIN session_pr_merge_heads USING (root_id, branch, url)"
                                " WHERE root_id = ? AND branch = ?", (root_id, branch)).fetchone()
        if prior and prior["merged_at"] is not None:
            try:
                if not session_review.new_since_merge(
                        db, home, prior["pushed_sha"], prior["forge_head_sha"], prior["local_head_sha"]):
                    return []
            except git.GitError:
                if strict:
                    raise
                return []  # Leave this preparation out until its checkout can be read.
        prep_sha, checks = prep["sha"], prep["state"]
        source = json.dumps([root_id, branch, prior["opened_at"] if prior else None, "prep"])
        generation = _pr_generation(db, source, checks)
        request_id = f"{source}:{generation}"
        if checks == "passed":
            item = InboxItemDTO(kind="pr_ready", reason="PR ready for your approval", detail=prep["title"],
                                request_id=request_id, **link)
        else:
            item = InboxItemDTO(kind="pr_failed", reason=f"PR checks failed: {prep['check_cmd']}", title=prep["title"] or None,
                                detail=prep["output"], request_id=request_id, **link)
    if _legacy_pr_dismissed(declined["sha"] if declined else None, item, generation, prep_sha, first_pr=prior is None):
        if item.url:
            db.writer.conn.execute("INSERT OR IGNORE INTO inbox_dismissed (key) VALUES (?)", (_dismiss_key(item),))
        return []
    if generation == 1 or item.kind == "pr_opened":
        old_keys = [_dismiss_key(item.model_copy(update={"request_id": None}))]
        if item.url:
            previous = json.dumps([root_id, branch, item.url])
            if item.kind == "pr_failed":
                saved = db.conn.execute("SELECT state, generation FROM inbox_pr_states WHERE source = ?", (previous,)).fetchone()
                # A saved pass already ended the old failure before this version first saw the PR.
                if not (saved and saved["state"] == "passed" and verdict == "failed"):
                    legacy_id = f"{previous}:{saved['generation'] if saved else 1}"
                    old_keys.append(_dismiss_key(item.model_copy(update={"request_id": legacy_id})))
            else:
                old_keys.append(_dismiss_key(item.model_copy(update={"request_id": previous})))
        if any(db.conn.execute("SELECT 1 FROM inbox_dismissed WHERE key = ?", (key,)).fetchone() for key in old_keys):
            db.writer.conn.execute("INSERT OR IGNORE INTO inbox_dismissed (key) VALUES (?)", (_dismiss_key(item),))
    return [item.model_copy(update=_pr_facts(home, prep_sha or head, checks))]


def permission_dismiss_key(agent_id: str, request_id: str) -> str:
    return json.dumps(["permission", agent_id, request_id])


def withdrawn_plan_changes_key(owner: str, doc_id: int | str | None) -> str:
    return json.dumps(["withdrawn_plan_changes", owner, doc_id])


def visual_dismiss_key(visual_id: str, rev: int) -> str:
    return json.dumps(["visual", visual_id, rev])


def visual_legacy_cutoff_key(visual_id: str) -> str:
    return json.dumps(["visual-legacy-cutoff", visual_id])


def _share_occurrence(item: InboxItemDTO, owner: str | None, org: str | None) -> str | None:
    if (item.kind == inbox_team.SHARED and item.doc and item.share_role and item.created_at
            and owner and item.from_person and item.from_person.sub):
        return json.dumps([item.kind, org, owner, item.doc, item.share_role, item.from_person.sub, item.created_at])
    return None


def _dismiss_key(item: InboxItemDTO, *, legacy: bool = False) -> str:
    if not legacy and item.kind == inbox_team.SHARED and item.item_key:
        return json.dumps([item.kind, item.item_key, item.created_at])
    if not legacy and item.kind == "plan_offer" and item.request_id:
        return json.dumps([item.kind, item.root_id, item.request_id])
    if not legacy and item.kind == "visual" and item.visual_kind != "plan" and item.visual_id and item.visual_rev is not None:
        return visual_dismiss_key(item.visual_id, item.visual_rev)
    if item.kind == "permission" and item.agent_id and item.permission and item.permission.request_id:
        return permission_dismiss_key(item.agent_id, item.permission.request_id)
    if item.kind == "job_incident" and item.request_id:
        return item.request_id
    if item.kind == inbox_github.KIND:
        return json.dumps([item.kind, item.request_id])   # one request, whatever the PR is titled later
    if item.kind in ("pr_opened", "pr_failed", "pr_ready") and item.request_id:
        if item.url and (item.request_id == (source := json.dumps([item.url]))
                         or item.request_id.startswith(f"{source}:")):
            return json.dumps([item.kind, item.request_id])
        return json.dumps([item.kind, item.root_id, item.request_id])
    if item.kind in ("plan_compare", "plan_compared"):
        # One per plan, version and turn, whatever the plan is titled or the count says later.
        return json.dumps([item.kind, item.visual_id, item.request_id])
    if item.kind == PLAN_REVISION:
        return json.dumps([item.kind, item.request_id])     # one request, whatever its plan is titled later
    if item.kind == "plan_approved":
        # One per plan, version and approver, whatever name the approver is shown under later.
        return json.dumps([item.kind, item.visual_id, item.request_id])
    if item.kind == "plan_ship_ready":
        # "Not yet": hidden until what's left of the plan changes. Counts and titles repeat, so the plan's
        # version and the ids of the cards not done (request_id) say what was put off.
        return json.dumps([item.kind, item.plan_id, item.plan_version, item.request_id])
    if item.kind == inbox_team.WAITING_APPROVAL and (waiting := item.waiting_approval) is not None:
        # A dismissal belongs to the version shown, even as approval progress changes.
        if waiting.needs == "revision":
            return json.dumps([item.kind, waiting.needs, item.item_key, waiting.version])
        return json.dumps([item.kind, item.root_id, waiting.plan, waiting.version])
    data = item.to_json()
    for k in ("decision_count", "from_name", "file_count", "checks_state", "access_role", "share_role", "pr_head_sha",
              "session_title", "session_repo", "session_goal", "worker_name", "worker_task",
              "visual_kind", "visual_rev", "preflight", "plan_version", "plan_writing", "product", "media_stories", "media_offer",
              "related", "waiting_approval", "created_at", "set_aside", "set_aside_until", "set_aside_note", "limited_until",
              "visual_has_choice", "held_tasks"):
        data.pop(k, None)  # enrichment preserves existing dismissal keys
    for k in ("plan_id", "doc_id", "title", "merged", "total", "not_done"):
        data.pop(k, None)  # "Ready to ship?" (keyed above) and card titles: keys stay as stored
    if item.kind == "visual" and item.reason == "plan is ready":
        data["reason"] = "visual is ready"  # wording used in stored dismissal keys
    if legacy and item.kind == "visual" and item.visual_kind != "plan":
        data["request_id"] = None
    if item.kind == "credentials" and item.preflight and item.preflight.kind == "key":
        # A key's card offers no sign-in; its key is the one it had when it did.
        data["action"] = action.to_json() if (action := _sign_in(item.preflight.provider)) else None
    if data.get("choices") is None:
        data.pop("choices", None)   # added later: an item without choices keeps the key it always had
    if data.get("chat") is None:
        data.pop("chat", None)      # Team chat's rows (c2): every other row keeps the key it always had
    # Added with the team Inbox, so every kind that existed before keeps the key
    # it always had (a dismissal stored then still hides its card). The group and
    # the read state never tell two rows apart, and a team row's read mark must
    # not bring back a row dismissed before it.
    data.pop("inbox_group", None)
    data.pop("read", None)
    if item.kind not in inbox_team.OWNERSHIP:
        data.pop("to_person", None)     # added with the ownership notices
    if item.kind not in inbox_team.NEW_KINDS and not (item.kind == inbox_team.CHANGES and item.item_key):
        for k in ("from_person", "item_key", "thread_id", "excerpt", "signoff"):
            data.pop(k, None)
    if item.kind == "question" or (item.kind == "waiting" and item.agent_id == item.root_id):
        data["detail"] = None       # its words came later; request_id tells one occurrence from the next
    return hashlib.sha256(json.dumps(data, sort_keys=True).encode()).hexdigest()


def dismissed_keys(db: DB) -> set[str]:
    return {r["key"] for r in db.conn.execute("SELECT key FROM inbox_dismissed")}


def _is_dismissed(item: InboxItemDTO, hidden: set[str]) -> bool:
    if _dismiss_key(item) in hidden:
        return True
    legacy = item.kind in (inbox_team.SHARED, "plan_offer") or (
        item.kind == "visual" and item.visual_kind != "plan" and item.visual_id
        and visual_legacy_cutoff_key(item.visual_id) not in hidden)
    return legacy and _dismiss_key(item, legacy=True) in hidden


def _requires_consent(item: InboxItemDTO) -> bool:
    return item.preflight is not None and item.preflight.kind == "consent"


def _visible_item(item: InboxItemDTO, hidden: set[str]) -> bool:
    return _requires_consent(item) or not _is_dismissed(item, hidden)


CARD_KINDS = ("permission", "prompt", "plan_offer", "visual", "pr_ready")


class CardState(Enum):
    OPEN = "open"
    CLOSED = "closed"
    UNKNOWN = "unknown"

    def __bool__(self) -> bool:
        """Existing callers only act on confirmed open cards."""
        return self is CardState.OPEN


def offer_ref(root_id: str, offer_id: str) -> str:
    """need_user's ``ref`` for a session's offer to plan first (``card_open``)."""
    return f"plan_offer:{root_id}:{offer_id}"


def card_open(db: DB, root_id: str, ref: str, *, handed_by: str | None = None) -> CardState:
    """Check that the named card is still available in this session's Inbox. A PR's is
    named by its branch (pr_ready:<branch>): whichever commit it is prepared at, it is one decision.
    ``handed_by``: the agent leaving the decision to the person. A worker's prompt still with
    its supervisor becomes the person's only by that supervisor's word."""
    from brindle.daemon import holds

    kind, _, target = ref.partition(":")
    owner, _, token = (root_id, "", target) if kind == "pr_ready" else target.partition(":")
    if kind not in CARD_KINDS or not owner or not token:
        return CardState.CLOSED
    try:
        agent = db.get_agent(owner)
        if (agent is None or view.past_worker(agent) or identity_lock.locked_by(owner)
                or autopilot.root_of(db, owner) != root_id):
            return CardState.CLOSED
        hidden = dismissed_keys(db)
        if kind in ("plan_offer", "visual", "pr_ready"):
            if owner != root_id:
                return CardState.CLOSED
            if kind == "plan_offer":
                candidates = (item for item in _plan_offer_items(db, None, root_id=owner) if item.request_id == token)
            elif kind == "visual":
                visual_items, _ = _visual_items(db, None, set())
                candidates = (item for item in visual_items if item.root_id == owner and f"{item.visual_id}:{item.visual_rev}" == token
                              and item.visual_kind == "visual" and item.visual_has_choice)
            else:
                home = db.get_workspace(agent.workspace_id)
                if home is None or home.branch != token:
                    return CardState.CLOSED
                link = {"agent_id": owner, "workspace_id": agent.workspace_id, "root_id": root_id}
                pr_items = _pr_items(db, root_id, home.branch, home, link, strict=True)
                candidates = (item for item in pr_items if item.kind == "pr_ready")
            # PR production can migrate old dismissal keys.
            if kind == "pr_ready":
                hidden = dismissed_keys(db)
            return CardState.OPEN if any(_visible_item(item, hidden) for item in candidates) else CardState.CLOSED
        if _closed(agent):
            return CardState.CLOSED
        rows = [r for r in db.permission_requests_of(owner) if r["channel"] in ("hook", "supervisor")]
        if kind == "permission":
            for row in rows:
                if row["tool_use_id"] != token:
                    continue
                digest = permissions.request_digest(row["request"], row["suggestions"])
                live = holds.live_request_ids(owner, [token], rows={token: [digest, row["channel"]]})
                if live is None:
                    return CardState.UNKNOWN
                if token in live:
                    item = InboxItemDTO(kind="permission", reason="asks permission", agent_id=owner,
                                        permission=PermissionDTO(via="hook", request_id=token))
                    return CardState.OPEN if _visible_item(item, hidden) else CardState.CLOSED
        if agent.status != "waiting" or not agent.tmux_window:
            return CardState.CLOSED
        live = holds.live_request_ids(owner, [r["tool_use_id"] for r in rows])
        if live is None:
            return CardState.UNKNOWN
        if live:
            return CardState.CLOSED
        screen = tmux.capture(agent.tmux_window, lines=60, server=agents.server_of(agent))
        if kind == "prompt":
            prompt = worker_prompts.current(db, agent, screen)
            if prompt is None or worker_prompts.card_token(agent, prompt, screen) != token:
                return CardState.CLOSED
            if worker_prompts.with_supervisor(db, agent) and (
                    handed_by is None or handed_by != agent.parent_id or not worker_prompts.escalate(db, agent, prompt.request_id, strict_capture=True)):
                return CardState.CLOSED
        link = {"agent_id": owner, "workspace_id": agent.workspace_id, "root_id": root_id}
        a = {"id": owner, "status": agent.status, "waiting_on": db.get_agent_wait(owner)}
        for item in _agent_attention_items(db, agent, a, {}, link, {}, {},
                                           reconcile_requests=False, screen=screen):
            if not _visible_item(item, hidden):
                continue
            if kind == "permission" and item.permission and item.permission.request_id == token:
                return CardState.OPEN
            if kind == "prompt" and (item.kind == "waiting" or (
                    item.kind == "question" and (item.request_id or "").split(":", 1)[0] == token)):
                return CardState.OPEN
    except Exception:  # noqa: BLE001 - an interrupted check is inconclusive
        log.info("brindle: couldn't tell whether card %s is open", ref, exc_info=True)
        return CardState.UNKNOWN
    return CardState.CLOSED


def question_was_dismissed(db: DB, agent: Agent, occurrence: str) -> bool:
    """Older Inbox clients could hide a question without releasing its wait."""
    card = InboxItemDTO(kind="question", reason="has a question", request_id=occurrence,
                        agent_id=agent.id, root_id=agent.id, workspace_id=agent.workspace_id)
    return db.conn.execute("SELECT 1 FROM inbox_dismissed WHERE key=?", (_dismiss_key(card),)).fetchone() is not None


def _credential_route(db: DB, agent: Agent) -> tuple[str, str]:
    """What ``agent`` signs in with: its provider, and its profile's env and
    ``auth`` (as provider_health keeps a refusal) over its CLI's own home.
    A profile that can't be read is unknown: a route of that agent's alone."""
    if route := agents.launched_credential_route(db, agent):
        return agent.provider, route
    profile = limit_report._agent_route_profile(agent, db.get_workspace(agent.workspace_id))
    if profile is None:
        return agent.provider, f"agent:{agent.id}"
    return agent.provider, provider_health.credential_route(agent.provider, profile.env, profile.auth,
                                                            agent.config_home)


def _explicit_key(agent: Agent, repo_root: str, profile) -> tuple[str, str] | None:
    """The key ``agent`` runs with by its profile's or the environment's word,
    which no sign-in replaces: its variable, and where it is set ("profile",
    "environment", or "stored" for ``auth: api_key`` with neither). Never the
    value. A stored key an ``auto`` profile picks up isn't looked for: the
    Inbox is read in the background, which must not open the keychain."""
    from brindle import cloud_login, handover, pane_auth, providers

    if agent.provider == "antigravity" and not providers.agy_uses_gemini_key():
        return None
    m = agents.managed(repo_root)
    # A relaunch keeps the agent's provider, though its profile was moved to another since.
    profile = dataclasses.replace(profile, provider=agent.provider)
    # The route as a launch takes it: another provider's cloud setting says nothing of this one's.
    env = handover._route_env(profile, m)
    if env is None:      # Claude Code's managed settings sign it in: a launch strips every key of the person's
        return None
    if cloud_login.provider_from_env({**os.environ, **env, **cloud_login.profile_env(profile, env)}):
        return None
    # As a launch takes it: an interactive pane signed in with ChatGPT runs on that, whatever keys are set.
    home = {"CODEX_HOME": agent.config_home} if agent.config_home else {}
    if agent.provider == "codex" and not agent.headless and providers.codex_chatgpt_login({**os.environ, **env, **home}):
        return None
    denied = pane_auth.deny_names(agent.provider, profile.auth, m)
    keys = pane_auth.API_KEYS.get(agent.provider, ())
    # Claude Code takes the token over the key, and its subscription token last.
    names = ("ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_API_KEY", "CLAUDE_CODE_OAUTH_TOKEN") if agent.provider == "claude" else keys
    for name in names:
        # A blank line in the profile keeps the environment's key out.
        if name not in denied and profile.env.get(name, os.environ.get(name, "")).strip():
            return name, "profile" if name in profile.env else "environment"
    stored = [n for n in keys if n not in denied and n not in profile.env]
    return (stored[0], "stored") if profile.auth == "api_key" and stored else None


def _with_recovery(db: DB, item: InboxItemDTO) -> InboxItemDTO:
    """A credentials card with what repairs its agent's own route: a sign-in,
    checked for that agent, or the key to replace and where it is set. One
    whose route can't be read keeps the provider's plain sign-in."""
    if item.kind != "credentials" or item.action is None or (agent := db.get_agent(item.agent_id)) is None:
        return item
    ws = db.get_workspace(agent.workspace_id)
    profile = limit_report._agent_route_profile(agent, ws)
    if ws is None or profile is None:
        return item
    try:
        key = _explicit_key(agent, ws.repo_root, profile)
    except (agents.AgentError, ProfileError):      # the org's rules or the route can't be read: nothing says which key
        return item
    if key is None:
        login = PreflightActionDTO(name="login", method=item.action.method, path=item.action.path,
                                   body={"repo": ws.repo_root, "profile": profile.name, "agent": agent.id})
        return item.model_copy(update={"preflight": PreflightItemDTO(
            kind="signin", id=f"{agent.provider}.signin", provider=agent.provider, title="Sign in again",
            detail="", action=login)})
    name, where = key
    detail = {"profile": f"Profile {profile.name} (or one it extends) sets env.{name}. Put a working key there",
              "environment": f"{name} is set in the environment brindle runs in. Change it there, restart brindle",
              "stored": f"Profile {profile.name} runs on an API key. Save a working {name}"}[where]
    # Only a stored key is brindle's to replace: a profile's or the environment's own wins over it.
    save = PreflightActionDTO(name="set_key", method="PUT", path=f"/v1/keys/{name}") if where == "stored" else None
    return item.model_copy(update={"action": None, "preflight": PreflightItemDTO(
        kind="key", id=f"key.{name}", provider=agent.provider, title=f"Replace {name} for {profile.name}",
        detail=f"{detail}, then restart the agent.", action=save)})


def _same_sign_in(db: DB, item: InboxItemDTO) -> list[InboxItemDTO]:
    """The credentials cards ``item`` stood for (``_one_sign_in_each``): the
    other agents on its credential route that had failed by then. A later
    failure asks again."""
    agent = db.get_agent(item.agent_id) if item.agent_id else None
    if agent is None:
        return []
    rows = db.conn.execute("SELECT id, workspace_id, status_since FROM agents WHERE provider = ? AND id != ?"
                           " AND status = 'failed' AND failed_why = 'auth' AND dismissed_at IS NULL"
                           " AND COALESCE(status_since, 0) <= ?",
                           (agent.provider, agent.id, _failed_at(item))).fetchall()
    route = _credential_route(db, agent) if rows else None
    return [item.model_copy(update={"agent_id": r["id"], "workspace_id": r["workspace_id"],
                                    "root_id": autopilot.root_of(db, r["id"]), "request_id": str(r["status_since"])})
            for r in rows if not identity_lock.locked_by(r["id"])
            and (other := db.get_agent(r["id"])) is not None and _credential_route(db, other) == route]


def _failed_at(item: InboxItemDTO) -> float:
    """When a credentials card's agent failed (its request_id), 0 where the row never kept it."""
    try:
        return float(item.request_id or 0)
    except ValueError:
        return 0.0


def dismiss_item(db: DB, value: dict) -> dict:
    """Hide this notification without submitting an answer.

    Bind the marker to the snapshot shown, so a newer proposal still appears.
    Dismissing a question releases its wait. Hook requests use their own
    identity across grouped and individual cards.
    """
    try:
        item = InboxItemDTO.model_validate(value)
    except ValueError as e:
        raise ServiceError("invalid", "invalid inbox item", 400) from e
    if _requires_consent(item):
        raise ServiceError("conflict", "This worker still needs consent", 409)
    if item.kind == PAUSED:
        raise ServiceError("conflict", "This session stays paused until you reply to it", 409)
    from brindle import visuals

    recipients = []
    visual_dismissal = None
    share = _share_occurrence(item, *_my_identity(None, None)) if item.kind == inbox_team.SHARED else None
    # Before the write: it reads profiles.
    same_sign_in = _same_sign_in(db, item) if item.kind == "credentials" else []
    with db.tx() as c:
        c.executemany("INSERT OR IGNORE INTO inbox_dismissed (key) VALUES (?)",
                      [(_dismiss_key(card),) for card in (item, *same_sign_in)])
        if share:
            c.execute("INSERT OR IGNORE INTO inbox_dismissed (key) VALUES (?)", (share,))
        if item.kind == "question" and item.agent_id and item.request_id and not item.choices:
            current = autopilot.inbox_question(db, item.agent_id, asked_only=True)
            if current and current[0] == item.request_id:
                recipients = visuals.queue_dismissal_notice(db, item.agent_id, "the question", current[1])
                autopilot.settle_question(db, item.agent_id, item.request_id, dismissed=True, asked_by=current[1])
        if item.kind == "visual" and item.visual_id and item.visual_rev is not None and c.execute(
                "SELECT 1 FROM visuals WHERE id=? AND rev=? AND kind='visual'", (item.visual_id, item.visual_rev)).fetchone():
            visual = visuals.get(db, item.visual_id)
            if visual["options"] or visual["choices"]:
                notified = visuals.dismiss_choice_revision(db, visual)
                if notified is not None:
                    visual_dismissal = (visual, notified)
    if visual_dismissal is not None:
        visuals.finish_choice_dismissal(db, *visual_dismissal)
    else:
        visuals.flush_dismissal_notices(db, recipients)
    if item.agent_id:
        bus.publish_agent(db, "inbox.dismissed", item.agent_id)
    else:
        bus.publish(db, "inbox.dismissed")
    return {"dismissed": True}


def _agent_attention_items(db: DB, row: Agent, a: dict, ws: dict, link: dict,
                           menu_bindings: dict[tuple[str, str], tuple[str, str]],
                           pane_questions: dict[str, worker_prompts.Prompt], *,
                           reconcile_requests: bool = True, screen: str | None = None) -> list[InboxItemDTO]:
    out: list[InboxItemDTO] = []
    reason = needs_you(a, ws)
    # A request the hook holds is pending whatever the screen shows meanwhile.
    pending = (pending_permissions(db, row, pane_questions=pane_questions,
                                   reconcile_requests=reconcile_requests, screen=screen)
               if a["status"] == "waiting" or HOLDS.of_agent(row.id) else [])
    asking = [p for p in pending if _answerable(row, p)]
    out += [InboxItemDTO(kind="permission", reason="asks permission", detail=p.request.summary() if p.request
                         else None, permission=p.dto, **link) if p.via != "pane"
            else InboxItemDTO(kind="permission", reason="asks permission at its own prompt",
                              detail=f"{worker_prompts.who(db, row)} {p.dto.wording}", permission=p.dto, **link)
            for p in asking]
    # A request its supervisor is answering, or brindle is still deciding, isn't the person's yet.
    if (reason and not asking and a["status"] == "waiting"
            and (any((h := HOLDS.held(row.id, p.dto.request_id)) is not None and h.answer is not None
                     for p in pending if p.via == "hook")
                 or permission_routing.waits_on_supervisor(db, row) or worker_prompts.withheld(db, row)
                 or agents.hook_deciding_permission(db, row))):
        reason = None
    menu = _pane_question(row, screen) if reason and not asking and a["status"] == "waiting" else None
    if menu:
        # Claude's question menu: a question card with its choices (choose_answer picks one).
        token, binding = _menu_request(db, row, link["root_id"], menu)
        if binding:
            menu_bindings[row.id, token] = binding
        out.append(InboxItemDTO(kind="question", reason="has a question", **link, detail=menu.question,
                                request_id=token,
                                choices=[InboxChoiceDTO(id=n, label=label) for n, label in menu.choices]))
    elif reason and not asking:
        kind = _kind(a, ws, reason)
        # The live autopilot row below is authoritative for questions, even with a cached snapshot.
        if kind not in ("question", "merge_failed") and not (
                kind == "review" and row.merge_failed and not row.pipeline):
            detail = None
            if (row.failed_why or "").startswith("review: "):
                detail = row.failed_why.removeprefix("review: ")
            elif kind == "waiting":
                if row.id in pane_questions:
                    prompt = pane_questions[row.id]
                    detail = (worker_prompts.sentence(db, row, prompt, width=None) if row.parent_id
                              else worker_prompts.predicate(prompt, width=None))
                else:
                    detail = worker_prompts.described(db, row)
            out.append(InboxItemDTO(kind=kind, reason=reason, **link,
                                    title=(ws or {}).get("branch") if kind == "review" else None,
                                    request_id=str(row.status_since) if kind in ("waiting", "credentials", "failed") else None,
                                    detail=detail,
                                    action=_sign_in(row.provider) if kind == "credentials" else None))
    return out


def items(db: DB, repo_root: str | None, panes: dict[str, bool] | None = None,
          known_git: view.KnownGit | None = None, *, snapshot_rows: list[dict] | None = None,
          expected_org: str | None = None, expected_sub: str | None = None) -> list[InboxItemDTO]:
    """Everything waiting on a person in ``repo_root``'s sessions (every
    session when None), then the org's unread notices. Each agent's item
    names its session (``root_id``), so the app can link into it.
    ``known_git``: as for ``view.snapshot``. ``snapshot_rows`` reuses a rendering
    already made for the adjacent snapshot request."""
    from brindle import provider_updates

    out: list[InboxItemDTO] = provider_updates.inbox_items(db)
    shown: set[str] = set()
    askers: dict[str, str] = {}
    pr_branches: dict[str, str] = {}
    menu_bindings: dict[tuple[str, str], tuple[str, str]] = {}
    pane_questions: dict[str, worker_prompts.Prompt] = {}
    occurrences = {r["source"]: r["generation"] for r in db.conn.execute("SELECT source, generation FROM inbox_occurrences")}
    if snapshot_rows is None:
        snapshot_rows = view.snapshot(db, repo_root, panes=panes, known_git=known_git)
    for ws in snapshot_rows:
        shown.update(a["id"] for a in ws["agents"])
        for a in ws["agents"]:
            if a.get("locked"):
                continue   # another identity's session: structure only, nothing read from it
            row = db.get_agent(a["id"])
            if row is None:
                continue
            if a["status"] == "waiting" and row.status != "waiting":
                a = {**a, "status": row.status}
            # Decided afresh below (routed, then withheld): the snapshot's word may be older.
            a = {**a, "deciding": False}
            link = {"agent_id": a["id"], "workspace_id": ws["id"], "root_id": autopilot.root_of(db, a["id"])}
            drop_orphan_requests(db, row)   # whatever the agent's status: a cancelled call's row
            out += _agent_attention_items(db, row, a, ws, link, menu_bindings, pane_questions)
            # A worker's plan proposal is its supervisor's to approve (approve_plan); it is
            # never an Inbox card. The supervisor decides whether the person should weigh in.
            if row.parent_id is not None:
                continue
            ap = db.get_autopilot(row.id)
            # The workspace holds one asking id; each root's own state is the truth.
            # A session handed to another (a provider switch) asks nothing: its
            # successor carries on, and the switch has its own card.
            if ap and ap.state == "blocked" and not sessions.handed_away(ap):
                occurrence = str(occurrences.get(f"question:{a['id']}", 0))
                if ap.question and (question := autopilot.inbox_question(db, row.id, questions=[ap.question])):
                    occurrence, asker = question
                    askers[row.id] = asker or row.id
                    out.append(InboxItemDTO(kind="question", reason="has a question", **link, detail=ap.question,
                                            request_id=occurrence))
                if not autopilot.held(ap):
                    # brindle stopped it (budget, audit cap, usage limit, credentials): nobody asked anything.
                    out.append(InboxItemDTO(kind=PAUSED, reason="paused", **link, detail=ap.note,
                                            request_id=occurrence))
            if ap and autopilot.proposing(ap):
                checks = json.loads(ap.proposal).get("checks") or []
                out.append(InboxItemDTO(kind="proposed_checks", reason="checks proposed", **link,
                                        detail="\n".join(checks)))
            home = db.get_workspace(row.workspace_id)
            if home:
                out += _pr_items(db, row.id, home.branch, home, link)
                pr_branches[row.id] = home.branch
            if home and (stuck := session_sync.needs_you(db, home)):
                out.append(InboxItemDTO(kind="sync_conflict", reason="session branch conflicts with origin",
                                        detail=stuck, **link))
            login = db.get_login_state(row.id)
            if login and login.state == "auth_paused":
                out.append(InboxItemDTO(kind="login", reason="cloud login expired",
                                        request_id=str(occurrences.get(f"login:{a['id']}", 0)),
                                        **{**link, "agent_id": login.agent_id or a["id"]},
                                        detail=login.refresh_cmd))
    from brindle import inbox_team_work, plans
    from brindle.pro import auth

    # Bind every account-backed source to the same feed owner, even if sign-in
    # changes while assembling the local cards. Older clients send neither key.
    scoped = expected_org is not None or expected_sub is not None
    signin = auth.signin_generation_or_none()
    me, org_id = _my_identity(expected_org, expected_sub)
    if scoped:
        notices = _org_notices(expected_org) if me is not None else []
    else:
        notices = _org_notices()
    # A Library sync can settle a wait between reads. Use the same local state for both sides of the handoff.
    with db.snapshot():
        # Keep the approval notices for every repo when deciding which feed progress to omit.
        approvals = plans.approval_inbox_items(db, None, me)
        waiting = _waiting_approval_items(db, repo_root, me, org_id=org_id)
        progress_docs = {i.doc for i in (*approvals, *waiting) if i.doc is not None
                         and (i.waiting_approval is None or i.waiting_approval.needs == "approval")}
        team_items = _team_items(db, me, progress_docs) + _unsent_items(db, me)
        if scoped:
            team_items = [i for i in team_items if i.chat is None or i.chat.org == expected_org]
        team_changes = {i.doc for i in team_items if i.kind == inbox_team.CHANGES}
        # Prefer the author's cross-device notice, which carries the reviewer and their note.
        reviews = _review_items(db, repo_root, me) if me is not None else []
        shared = inbox_team_work.current(me, org_id)
        if me and org_id and shared is not None:
            reviews, team_items, sent = _merge_team_waits(db, me, org_id, shared, reviews, team_items,
                                                        show_sent=repo_root is None)
            waiting.extend(sent)
            if shared.incoming is None:
                waiting.append(InboxItemDTO(kind=inbox_team.WAITS_UNAVAILABLE, reason="Can't reach Team chat right now",
                                            read=True))
        review_items = [i for i in reviews if i.kind != inbox_team.CHANGES or i.doc not in team_changes]
        requested_docs = {i.doc for i in reviews if i.kind == inbox_team.REVIEW}
        waiting_plans = {i.waiting_approval.plan for i in waiting if i.waiting_approval is not None
                         and i.waiting_approval.needs == "approval"}
        # The in-memory review queue can advance while the Inbox DB snapshot is open.
        if shared is not None and shared.incoming is not None:
            owned_docs = {i.doc for i in waiting if i.waiting_approval and i.waiting_approval.needs == "approval"}
            waiting = [i for i in waiting if i.waiting_approval is None or (
                i.doc not in requested_docs and (i.waiting_approval.needs != "revision" or i.doc not in owned_docs))]
        else:
            waiting = [i for i in waiting if i.doc not in requested_docs
                       or i.waiting_approval is None or i.waiting_approval.needs != "revision"]
        visual_items, visual_questions = _visual_items(db, repo_root, waiting_plans)
    all_items = (out + _merge_failure_items(db, repo_root, panes) + _job_items(db, repo_root) + _idle_items(db, repo_root)
                 + _local_model_items(db)
                 + _doc_items(db, repo_root, shown) + review_items
                 # One card per provider limit: sessions to switch and workers'
                 # handovers (brindle.handover) on it alike.
                 + visual_items + provider_switch.inbox_items(db, repo_root)
                 + _plan_offer_items(db, repo_root) + _paused_plan_items(db, repo_root)
                 + _plan_revision_items(db, repo_root)
                 + _ship_ready_items(db, repo_root, me)
                 + _plan_approval_items(db, repo_root, _not_the_final(approvals, review_items))
                 + _unlocked(plans.comparison_inbox_items(db, repo_root, me)) + _setup_items()
                 + _worker_consents(db, repo_root)
                 + _org_blocks(db, repo_root) + notices + team_items + waiting
                 + inbox_github.items(db, repo_root))
    # Requests can outlive the live snapshot (notably document requests).
    # Paused sessions keep theirs, but dismissed/replaced workers do not ask
    # for attention again just because a historical request is still stored.
    hidden = dismissed_keys(db)
    active = [i for i in all_items if not i.agent_id
              or (a := db.get_agent(i.agent_id)) is None or not view.past_worker(a)]
    shown_items = [i for i in _reconcile_rows(db, active, hidden, me, org_id) if _visible_item(i, hidden)]
    shown_items = _one_card_per_asked_plan(_one_sign_in_each(db, shown_items))
    choosing = {visual_questions[i.visual_id] for i in shown_items if i.kind == "visual" and i.visual_id in visual_questions}
    # Resolve after dismissals so a hidden card can't hide the remaining way to answer.
    replaced = choosing.copy()
    replaced_waits = set()
    approvals = {i.root_id: (f"pr_ready:{pr_branches[i.root_id]}",) for i in shown_items
                 if i.kind == "pr_ready" and i.root_id in pr_branches}
    for item in shown_items:
        if item.kind != "question":
            continue
        key = (item.agent_id, item.request_id)
        if binding := menu_bindings.get(key):
            replaced.add(key if binding in choosing else binding)
        elif not item.choices and item.root_id in askers:
            if item.request_id and (
                    autopilot.confirming_pr(db, item.root_id, item.request_id)
                    or autopilot.question_card_ref(db, item.root_id, item.request_id) in approvals.get(item.root_id, ())):
                replaced.add(key)
            owner = askers[item.root_id]
            if owner in pane_questions and autopilot.same_question(pane_questions[owner].question, item.detail or ""):
                replaced_waits.add(owner)
    visible = [i.model_copy(update={"inbox_group": inbox_team.group(i.kind, i.share_role, i.chat, read=i.read)})
               for i in shown_items if not (i.kind == "question" and (i.agent_id, i.request_id) in replaced)
               and not (i.kind == "waiting" and i.agent_id in replaced_waits)]
    if (not scoped or me is not None) and (me is None or signin is not None):
        visible = _related_items(db, visible, me, signin=signin, org=expected_org)
    visible = [_with_recovery(db, _with_earlier_answer(db, i, menu_bindings, visual_questions)) for i in visible]
    return _with_session_context(db, visible, askers) + _media_items(hidden)


def _with_earlier_answer(db: DB, item: InboxItemDTO, menus: dict[tuple[str, str], tuple[str, str]],
                         visual_questions: dict[str, tuple[str, str]]) -> InboxItemDTO:
    """The card that asks a need_user question (its own, its menu's or its
    visual's) also says why the person's related earlier answer didn't settle it."""
    binding = None
    if item.kind == "visual":
        binding = visual_questions.get(item.visual_id)
    elif item.kind == "question" and item.agent_id and item.request_id:
        binding = menus.get((item.agent_id, item.request_id)) if item.choices else (item.agent_id, item.request_id)
    note = autopilot.asked_again(db, *binding) if binding else None
    return item.model_copy(update={"detail": f"{item.detail or ''}\n\n{note}"}) if note else item


def _one_sign_in_each(db: DB, items: list[InboxItemDTO]) -> list[InboxItemDTO]:
    """One credentials card per credential route (``_credential_route``), its
    newest failure's: one sign-in, or one new key, answers them all."""
    if sum(i.kind == "credentials" for i in items) < 2:
        return items
    newest: dict[tuple[str, str], InboxItemDTO] = {}
    failed: dict[str, tuple[str, str]] = {}     # agent -> its route, for each credentials card
    for item in items:
        if item.kind != "credentials" or (agent := db.get_agent(item.agent_id)) is None:
            continue
        route = failed[agent.id] = _credential_route(db, agent)
        best = newest.get(route)
        if best is None or _failed_at(item) > _failed_at(best):
            newest[route] = item
    return [i for i in items if i.kind != "credentials" or i.agent_id not in failed
            or newest[failed[i.agent_id]] is i]


def _merge_failure_items(db: DB, repo_root: str | None, panes: dict[str, bool] | None) -> list[InboxItemDTO]:
    # Stopped supervisors and their workers can leave the sidebar snapshot while the branch still needs help.
    failed = {r["workspace_id"] for r in db.conn.execute(
        "SELECT DISTINCT workspace_id FROM agents WHERE merge_failed IS NOT NULL AND pipeline IS NULL AND dismissed_at IS NULL")}
    if not failed:
        return []
    now = time.time()
    counts = view.KnownGit(db, now=now)
    out = []
    for ws in view.session_workspaces(db, repo_root):
        if ws.id not in failed:
            continue
        worker = pipeline.piped_worker(db, ws)
        if worker is None or not worker.merge_failed or worker.pipeline or view.past_worker(worker):
            continue
        root = autopilot.root_of(db, worker.id)
        if identity_lock.locked_by(worker.id) or identity_lock.locked_by(root):
            continue
        if ws.kind == "worktree" and counts(ws).ahead == 0:
            members = db.list_agents(ws.id)
            try:
                alive = {a.id for a in members if agents.is_alive(a, panes)}
            except (tmux.TmuxError, OSError):
                alive = {worker.id}  # unsafe to conclude the branch has retired
            if view.retired(db, ws, alive, now, members, counts):
                continue
        state = pipeline.review_state(db, ws, head_reader=lambda: status_cache.read_head(ws.path),
                                      for_person=True, now=now, panes=panes)
        if state and state.startswith("merge failed:"):
            out.append(InboxItemDTO(kind="merge_failed", reason=state, agent_id=worker.id, title=ws.branch,
                                    workspace_id=ws.id, root_id=root))
    return out


def _with_session_context(db: DB, items: list[InboxItemDTO], askers: dict[str, str]) -> list[InboxItemDTO]:
    context = {}
    goals = {}
    for root in {i.root_id for i in items if i.root_id}:
        agent = db.get_agent(root)
        if agent is None or identity_lock.locked_by(root):
            continue
        ws = db.get_workspace(agent.workspace_id)
        ap = db.get_autopilot(root)
        goals[root] = ap.goal if ap else None
        label = sessions.display_name(db, root) or (sessions.clean_label(ap.goal) if ap else None)
        context[root] = {"session_title": label, "session_repo": ws.repo_root if ws else None}
    out = []
    for item in items:
        if item.root_id not in context:
            out.append(item)
            continue
        fields = context[item.root_id].copy()
        if item.kind in ("question", "waiting", "permission", PAUSED) and not item.chat:
            goal = goals[item.root_id]
            fields["session_goal"] = sessions.clean_label(agents.first_line(goal)) if goal else None
            if goal and fields["session_title"] == sessions.clean_label(goal):
                fields["session_title"] = fields["session_goal"]
            owner = item.agent_id
            if item.kind == "question" and not item.choices:
                owner = askers.get(item.root_id)
            if owner and owner != item.root_id and not identity_lock.locked_by(owner):
                worker = db.get_agent(owner)
                if worker and autopilot.root_of(db, owner) == item.root_id:
                    fields.update(worker_name=worker.name or worker.profile,
                                  worker_task=agents.first_line(worker.task) if worker.task else None)
        out.append(item.model_copy(update=fields))
    return out


def _review_failures(db: DB, items: list[InboxItemDTO], hidden: set[str]) -> list[InboxItemDTO]:
    represented = set()
    replacements = {}
    for review in items:
        if review.kind != "review" or not review.workspace_id or not review.reason.startswith("needs you: "):
            continue
        reason = review.reason.removeprefix("needs you: ")
        # The pipeline still reports failed reviewer attempts after the sweep closes their panes.
        rows = sorted((a for a in db.list_agents(review.workspace_id)
                       if a.mode == "review" and a.failed_why == f"review: {reason}"),
                      key=lambda a: (a.created_at, a.id))
        if not rows:
            continue
        represented.update(a.id for a in rows)
        latest = rows[-1]
        replacements[id(review)] = review.model_copy(update={"request_id": json.dumps([latest.id, str(latest.created_at)])})
        # The unversioned dismissal belongs to the oldest known failure, never to each subsequent one.
        legacy = _dismiss_key(review)
        if legacy in hidden:
            first = rows[0]
            prior = _dismiss_key(review.model_copy(update={"request_id": json.dumps([first.id, str(first.created_at)])}))
            with db.writer.tx() as c:
                if c.execute("DELETE FROM inbox_dismissed WHERE key = ?", (legacy,)).rowcount:
                    c.execute("INSERT OR IGNORE INTO inbox_dismissed (key) VALUES (?)", (prior,))
                if c.execute("SELECT 1 FROM inbox_dismissed WHERE key = ?", (prior,)).fetchone():
                    hidden.add(prior)
    return [replacements.get(id(i), i) for i in items if i.kind != "failed" or i.agent_id not in represented]


def _reconcile_rows(db: DB, items: list[InboxItemDTO], hidden: set[str], owner: str | None,
                    org: str | None) -> list[InboxItemDTO]:
    """Prefer the actionable representation of a single review, PR or share."""
    prs: dict[str, InboxItemDTO] = {}
    shares: dict[str, InboxItemDTO] = {}
    dismissed_shares = set()
    reviews = {(i.doc, i.from_person.sub) for i in items if i.kind == inbox_team.REVIEW and i.from_person}
    for item in items:
        if item.kind in ("pr_opened", "pr_failed") and item.url:
            old = prs.get(item.url)
            if old is None or (item.kind != "pr_failed", item.root_id or "") < (old.kind != "pr_failed", old.root_id or ""):
                prs[item.url] = item
        if occurrence := _share_occurrence(item, owner, org):
            # A dismissal under a prior key applies to any alias in this feed.
            if occurrence in hidden or _is_dismissed(item, hidden):
                dismissed_shares.add(occurrence)
            old = shares.get(occurrence)
            if old is None or (item.read and not old.read):
                shares[occurrence] = item

    return [i for i in _review_failures(db, items, hidden) if not (
        (i.kind in ("pr_opened", "pr_failed") and i.url and prs[i.url] is not i)
        or (i.kind == inbox_team.SHARED and i.share_role == "reviewer" and i.from_person
            and (i.doc, i.from_person.sub) in reviews)
        or ((occurrence := _share_occurrence(i, owner, org))
            and (occurrence in dismissed_shares or shares[occurrence] is not i))
    )]


def _merge_team_waits(db, me, org, shared, reviews, team_items, *, show_sent):
    from brindle import chat_cache, inbox_team_work

    since = [wait.since for wait in shared.incoming or () if wait.kind == "work_request"]
    sent_since = {}
    for item in shared.sent if show_sent else ():
        start = item.created_at or 0
        if not start and item.set_aside_at:
            # Older servers may omit the original ask time when set aside.
            start = int(datetime.fromisoformat(item.set_aside_at).timestamp())
        sent_since[item.request_id] = start
    since.extend(sent_since.values())
    ended = chat_cache.request_wait_endings(db, org, me, min(since)) if since else {}
    if shared.incoming is not None:
        plans = {}
        received = {}
        for wait in shared.incoming:
            if wait.kind == "plan":
                plans.setdefault(wait.id, wait)
            # Terminal events settle this request ID. A subsequent clarification can reuse it.
            elif (ended.get((wait.id, "terminal"), wait.since - 1) >= wait.since
                  or ((wait.need == "question" or wait.state == "submitted")
                      and ended.get((wait.id, wait.need), wait.since) > wait.since)):
                continue
            elif wait.need == "question":
                received[wait.id] = wait
            else:
                received.setdefault(wait.id, wait)
        # Optional reviews and Library-only plans still use the review queue.
        for index, item in enumerate(reviews):
            if item.kind != inbox_team.REVIEW or (wait := plans.pop(item.doc, None)) is None:
                continue
            reviews[index] = item.model_copy(update={"created_at": wait.since})
        for doc, wait in plans.items():
            reviews.append(InboxItemDTO(kind=inbox_team.REVIEW, reason="Review requested",
                                        doc=doc, detail=wait.title, created_at=wait.since,
                                        from_person=inbox_team_work.person(wait.waiter, shared.names)))
        known_requests = set()
        reconciled = []
        for item in team_items:
            chat = item.chat
            if item.kind == "chat_work_request" and chat and chat.org == org and chat.request:
                known_requests.add(chat.request)
                wait = received.get(chat.request)
                if (wait is not None and wait.need == "question" and chat.request_role == "sender"
                        and not chat.waiting and (item.created_at or 0) > wait.since):
                    wait = None
                # The live feed can be newer than this snapshot. Keep its card
                # even if the last complete shared read didn't include it.
                fields = {}
                if wait is not None:
                    fields.update(set_aside=wait.set_aside, set_aside_until=wait.until, set_aside_note=wait.note)
                if wait is not None and wait.need == "question":
                    fields.update(chat=chat.model_copy(update={"request_role": "sender", "waiting": True}),
                                  reason="Asked you")
                elif chat.request_role != "sender" and (
                    chat.request in shared.outgoing_questions or (wait is not None and wait.state == "working")
                ):
                    fields["chat"] = chat.model_copy(update={"waiting": False})
                if fields:
                    item = item.model_copy(update=fields)
            reconciled.append(item)
        team_items = reconciled
        for request, wait in received.items():
            if request in known_requests or (wait.need != "question" and wait.state != "submitted"):
                continue
            # The feed can already have hidden this ask after a local act. A
            # wait snapshot taken before that act must not put the card back.
            if db.conn.execute(
                "SELECT 1 FROM plan_outbox WHERE owner=? AND kind='request' AND state='sent'"
                " AND doc LIKE ? ESCAPE '!' AND tail=? AND client_id IN (?, ?, ?) LIMIT 1",
                (me, org.replace("!", "!!").replace("%", "!%").replace("_", "!_") + "/%",
                 f"/requests/{request}/act", f"act-accept-{request}", f"act-reject-{request}", f"act-delete-{request}"),
            ).fetchone() is None:
                team_items.append(inbox_team_work.incoming_request(wait, org, shared.names))
    if not show_sent:
        return reviews, team_items, []
    # A clarification needs an answer here. Otherwise the shelf owns the
    # open sent request, even when the feed has news about that same request.
    needs_answer = {item.chat.request for item in team_items if item.chat and item.chat.org == org and item.chat.waiting}
    sent = [item for item in shared.sent if item.request_id not in needs_answer
            and ended.get((item.request_id, "terminal"), -1) < sent_since[item.request_id]]
    sent_ids = {item.request_id for item in sent}
    return reviews, [item for item in team_items
                     if item.chat is None or item.chat.org != org or item.chat.request not in sent_ids], sent


def _related_items(db: DB, visible: list[InboxItemDTO], me: str | None, *,
                   signin: str | None, org: str | None) -> list[InboxItemDTO]:
    """Enrich visible questions within the search engine's per-Inbox budget."""
    from brindle.pro import auth, license

    deadline = inbox_related.inbox_deadline()
    repo_keys: dict[str, str | None] = {}
    found: dict[int, list[inbox_related.RelatedResult]] = {}
    shared: set[str] = set()
    used_shared: set[str] = set()
    used_claude = False
    claude_identity = None
    for index, item in enumerate(visible):
        if time.monotonic() >= deadline:
            break
        try:
            if item.kind == "question" and item.detail and item.workspace_id:
                ws = db.get_workspace(item.workspace_id)
                if ws is None:
                    continue
                repo, question = ws.repo_root, item.detail
                source = ("session", item.root_id) if item.root_id else None
            elif item.kind == inbox_team.COMMENT and me and item.doc and item.excerpt:
                # Team comments carry a Library ID. Resolve its project from this account's local copy.
                repos = db.conn.execute(
                    "SELECT DISTINCT v.repo_root FROM plans p JOIN visuals v ON v.id=p.id"
                    " LEFT JOIN plan_shares s ON s.plan_id=p.id"
                    " WHERE COALESCE(NULLIF(p.owner,''), s.owner)=? AND NOT COALESCE(s.access_refused,0)"
                    " AND (s.doc_id=? OR p.library_doc_id=?)", (me, item.doc, item.doc),
                ).fetchall()
                if len(repos) != 1:
                    continue
                repo, question = repos[0]["repo_root"], item.excerpt
                source = ("plan", item.doc)
            else:
                continue
            if not repo_keys:
                claude_identity = signin_pause.verified_claude_identity()
                if me and signin is not None:
                    if org is None and (ent := license.cached_entitlement()) is not None and ent.sub == me:
                        org = ent.org_id
                    shared = _readable_shared_plans(db, me, signin, org)
            if repo not in repo_keys:
                root = Path(repo).resolve()
                entries = status_cache.config_entries(root, read=False)
                if entries is None:
                    try:
                        origin = status_cache.local_origin(root)
                    except (OSError, ValueError):
                        origin = None
                    entries = None if origin is None else f"remote.origin.url\n{origin}"
                repo_keys[repo] = None if entries is None else knowledge.repo_key_from_config(root, entries)
            if repo_keys[repo] is None:
                found[index] = []       # which project this is can't be told, so no earlier link stays
                continue
            results = inbox_related.related(db, question, repo_root=repo, repo_key=repo_keys[repo], person=me,
                                            source=source, deadline=deadline, claude_identity=claude_identity,
                                            readable_shared_plans=shared)
            if results is not None:
                used_shared.update(str(r.target.id) for r in results if r.target.kind == "shared_plan")
                used_claude |= any(r.requires_claude_identity for r in results)
                found[index] = results
        except Exception:  # noqa: BLE001 - optional search results cannot break an Inbox read
            log.debug("Could not enrich an Inbox item with related results", exc_info=True)
    if not found:
        return visible
    try:
        claude_ok = not used_claude or claude_identity == signin_pause.verified_claude_identity()
        still_shared = _readable_shared_plans(db, me, signin, org) if used_shared and me and signin is not None else set()
        if signin != auth.signin_generation_or_none():
            return visible
    except Exception:  # noqa: BLE001 - an unavailable access check must not disclose results
        return visible
    enriched = visible.copy()
    for index, results in found.items():
        readable = [r for r in results if (claude_ok or not r.requires_claude_identity)
                    and (r.target.kind != "shared_plan" or str(r.target.id) in still_shared)]
        try:
            related = [InboxRelatedDTO.model_validate(result, from_attributes=True) for result in readable]
            enriched[index] = visible[index].model_copy(update={"related": related})
        except Exception:  # noqa: BLE001 - optional search results cannot break an Inbox read
            log.debug("Could not render an Inbox item's related results", exc_info=True)
    return enriched


def _readable_shared_plans(db: DB, me: str, signin: str, org: str | None) -> set[str]:
    from brindle import airgap
    from brindle.daemon import library_listings
    from brindle.pro import review_queue

    if airgap.enabled():
        return set()
    readable = library_listings.readable_design_ids(me, signin) | review_queue.readable_ids(me, signin)
    refused = set()
    for row in db.conn.execute(
        "SELECT s.doc_id, s.remote_rev, s.access_refused, s.org_id,"
        " EXISTS (SELECT 1 FROM plan_unshares u WHERE u.doc_id=s.doc_id AND u.owner=s.owner) AS unsharing"
        " FROM plan_shares s WHERE s.owner=? AND s.doc_id IS NOT NULL", (me,),
    ):
        if row["access_refused"] or row["unsharing"] or (row["org_id"] and row["org_id"] != org):
            refused.add(row["doc_id"])
        elif row["remote_rev"] > 0:
            readable.add(row["doc_id"])
    return readable - refused


def _media_items(hidden: set[str]) -> list[InboxItemDTO]:
    from contextlib import closing
    from sqlite3 import Error

    from brindle.media import batch, digest, missed, outreach
    from brindle.media.store import MediaStore

    try:
        with closing(MediaStore()) as store:
            batches = batch.inbox_items(store)
            digests = [
                InboxItemDTO(
                    kind="media_digest", product=batch.PRODUCT, request_id=report.week,
                    reason=f"Media digest · Week of {report.week}",
                    detail=digest.inbox_text(report), inbox_group="from_team",
                )
                for report in digest.inbox_items(store)
            ]
            offers = [
                InboxItemDTO(kind="media_offer", product=batch.PRODUCT, request_id=offer["id"],
                             reason=offer["title"], inbox_group="needs_you", media_offer=MediaOfferDTO.model_validate(offer))
                for offer in outreach.pending_offers(store)
            ]
            notes = []
            if store.switched_on() and store.exists():
                for row in store.conn.execute(
                    """SELECT q.id, q.text, q.state FROM media_deliveries q JOIN media_drafts d ON d.id = q.draft_id
                       WHERE q.revision = d.revision AND (
                           (q.state = 'blocked' AND (q.hosted_scope IS NOT NULL OR q.hosted_problem IS NOT NULL)
                            AND d.state = 'scheduled') OR q.hosted_problem = 'server_cancelled'
                       )
                       ORDER BY q.due_at, q.id"""
                ):
                    reason = "Media post cancelled" if row["state"] == "cancelled" else "Media post blocked"
                    note = InboxItemDTO(kind="media_post_blocked", product=batch.PRODUCT, request_id=row["id"],
                                        reason=reason, inbox_group="needs_you", detail=row["text"])
                    if _dismiss_key(note) not in hidden:
                        notes.append(note)
            if interest := missed.hosted_interest(store):
                note = InboxItemDTO(kind="media_hosting_interest", product=batch.PRODUCT, request_id=interest,
                                    reason="Hosted drafting interest saved", inbox_group="from_team",
                                    detail=f"Your interest is saved on {pidctl.THIS_MACHINE}. Hosted drafting is still in development.")
                if _dismiss_key(note) not in hidden:
                    notes.append(note)
    except (Error, OSError, ValueError, KeyError):
        # A damaged or unavailable Media store must not break the Dev Inbox.
        return []
    return [
        InboxItemDTO(
            kind="media_batch", product=item.product, reason=item.title,
            request_id=item.batch_id, detail=item.day.isoformat(), inbox_group="needs_you",
            media_stories=[
                MediaStoryDTO(
                    id=group.story_id, title=group.title,
                    drafts=[MediaDraftDTO(id=draft.id, platform=draft.platform.value,
                                          text=draft.text, revision=draft.revision)
                            for draft in group.drafts],
                )
                for group in item.groups
            ],
        )
        for item in batches
    ] + digests + offers + notes


def _job_items(db: DB, repo_root: str | None) -> list[InboxItemDTO]:
    """The person rung is the durable source of each job's inbox card."""
    out = []
    for incident in jobs.list_job_incidents(db, open_only=True):
        if incident.person_delivered_at is None:
            continue
        job = jobs.get_job(db, incident.job_id)
        if job is None or not job.is_active:
            continue
        ws = db.get_workspace(job.workspace_id)
        if ws is None or (repo_root is not None and ws.repo_root != repo_root):
            continue
        owner = db.get_agent(job.owner_agent_id)
        root_id = autopilot.root_of(db, job.owner_agent_id)
        if identity_lock.locked_by(job.owner_agent_id) or (
            root_id != job.owner_agent_id and identity_lock.locked_by(root_id)
        ):
            continue
        supervisor = ("The supervisor did not resolve it." if incident.supervisor_delivered_at is not None
                      else "The supervisor was unavailable.")
        out.append(InboxItemDTO(
            kind="job_incident",
            reason="Job needs attention",
            title=job.command_display,
            detail=f"{job.command_display} ({job.id}) is {', '.join(incident.reason_list)}. {supervisor}",
            request_id=incident.person_delivery_key,
            workspace_id=ws.id,
            agent_id=job.owner_agent_id if owner is not None and not view.past_worker(owner) else None,
            root_id=root_id,
        ))
    return out


def answer_question(db: DB, agent_id: str, text: str, request_id: str | None = None, *,
                    typed: bool = False) -> dict:
    """Accept the person's answer through the normal delivery queue and settle its question."""
    if not text.strip():
        raise ServiceError("invalid", "give text")
    with agents.delivery_lock(agent_id):
        question = autopilot.inbox_question(db, agent_id)
        if question is None or (request_id is not None and question[0] != request_id):
            raise ServiceError("conflict", "that question is no longer waiting for this answer", 409)
        occurrence, asked_by = question
        status = agents.send_answer(db, agent_id, text, asked_by, typed=typed)
        autopilot.settle_question(db, agent_id, occurrence, asked_by=asked_by, answer=text, complete=True)
    return {"status": status}


def _pane_question(agent: Agent, screen: str | None = None) -> prompt_answer.QuestionMenu | None:
    """The Claude question menu ``agent``'s pane shows, or None."""
    if agent.provider != "claude" or not agent.tmux_window or _closed(agent):
        return None
    if screen is None:
        try:
            screen = tmux.capture(agent.tmux_window, lines=60, server=agents.server_of(agent))
        except tmux.TmuxError:
            return None
    return prompt_answer.question_menu(screen)


def _menu_request(db: DB, agent: Agent, root_id: str, menu: prompt_answer.QuestionMenu) -> tuple[str, tuple[str, str] | None]:
    """Bind the pane token to the exact question occurrence this menu can answer."""
    token = menu.token(agent.status_since)
    question = autopilot.inbox_question(db, root_id, questions=[menu.question])
    if question and (question[1] or root_id) == agent.id:
        return f"{token}:{root_id}:{question[0]}", (root_id, question[0])
    return token, None


def choose_answer(db: DB, agent_id: str, token: str, choice: str | None = None, text: str | None = None) -> dict:
    """Answer the question menu ``agent_id``'s pane shows: choice ``choice``
    (its number key), or ``text`` typed into Claude's own "Type something."
    entry. ``token`` is the card's ``request_id``: the pane must still show
    that very question in the same spell of waiting, so a stale card never
    answers a newer question, even one with the same choices."""
    if (choice is None) == (text is None or not text.strip()):
        raise ServiceError("invalid", "give one of choice or text")
    agent = db.get_agent(agent_id)
    if agent is None:
        raise ServiceError("not_found", f"no agent {agent_id}", 404)
    with agents.delivery_lock(agent.id):
        fresh = db.get_agent(agent.id)
        if fresh is None:
            raise ServiceError("not_found", f"no agent {agent_id}", 404)
        identity_lock.ensure(fresh)   # another identity's session: never read or type into its pane
        menu = _pane_question(fresh) if fresh.status == "waiting" else None
        root_id = autopilot.root_of(db, fresh.id)
        expected, binding = _menu_request(db, fresh, root_id, menu) if menu else (None, None)
        if menu is None or expected != token:
            raise ServiceError("conflict", "that question is no longer waiting for this answer", 409)
        key = choice if choice is not None else menu.other
        if key is None or (choice is not None and choice not in {n for n, _ in menu.choices}):
            raise ServiceError("conflict", "the question doesn't offer that answer", 409)
        server = agents.server_of(fresh)

        def authorize() -> None:
            # Before every write: the delivery lock doesn't hold sign-in changes back,
            # so the same agent, pane and identity are checked again each time, the
            # identity asked afresh (a cached answer can predate a switch moments ago).
            now = db.get_agent(fresh.id)
            if (now is None or now.tmux_window != fresh.tmux_window or agents.server_of(now) != server
                    or now.provider != fresh.provider):
                raise ServiceError("conflict", "the agent's pane changed", 409)
            identity_lock.ensure(now, fresh=True)

        try:
            tmux.send_keys(fresh.tmux_window, key, server=server, authorize=authorize)
            if text is not None:
                tmux.paste(fresh.tmux_window, text.strip(), server=server, authorize=authorize)
        except tmux.TmuxError as e:
            raise ServiceError("conflict", "the agent's pane is gone", 409) from e
        db.finish_pane_question(fresh, menu.token(None))
        if binding:
            autopilot.settle_question(db, *binding, asked_by=fresh.id if fresh.id != root_id else None,
                                      answer=text if choice is None else dict(menu.choices)[choice], complete=True)
    return {"status": "chosen", "choice": key}


def _idle_items(db: DB, repo_root: str | None) -> list[InboxItemDTO]:
    """Supervisors the sweep stopped after days without input (brindle.reap),
    until they are continued or closed."""
    from brindle import reap

    out = []
    for a, detail in reap.idle_stopped(db):
        ws = db.get_workspace(a.workspace_id)
        if ws is None or (repo_root and ws.repo_root != repo_root) or identity_lock.locked_by(a.id):
            continue
        out.append(InboxItemDTO(kind="idle_stopped", reason="stopped while idle; `brindle continue` resumes it",
                                detail=detail, agent_id=a.id, workspace_id=ws.id, root_id=a.id))
    return out


def _local_model_items(db: DB) -> list[InboxItemDTO]:
    """A large local model left running (brindle.native.serve.long_running):
    one row per server run. The words never change, so it is announced once."""
    from brindle.native import serve

    return [InboxItemDTO(
        kind="local_model_running", reason="Local model still running", request_id=occurrence,
        detail=f"{model} has been running for hours and holds about {memory / 1024**3:.0f} GB of memory. "
               "If you're done with it, stop it in Settings › Workers & providers.")
        for occurrence, model, memory in serve.long_running(db)]


def _waiting_approval_items(db: DB, repo_root: str | None, owner: str | None, *,
                            org_id: str | None = None) -> list[InboxItemDTO]:
    """Project current waits into quiet Inbox rows."""
    from brindle import inbox_waiting

    workspace_by_root: dict[str, str] = {}

    def can_open(root_id: str) -> bool:
        root = db.get_agent(root_id)
        ws = db.get_workspace(root.workspace_id) if root else None
        if (ws is None or (repo_root is not None and not paths.same(ws.repo_root, repo_root))
                or identity_lock.locked_by(root_id)):
            return False
        workspace_by_root[root_id] = ws.id
        return True

    out = []
    for plan in inbox_waiting.items(db, owner, org_id=org_id, can_open_session=can_open):
        out.append(InboxItemDTO(
            kind=inbox_team.WAITING_APPROVAL, reason="Approval requested", detail=plan.title,
            doc=plan.doc_id, workspace_id=workspace_by_root[plan.root_id], root_id=plan.root_id, read=True,
            waiting_approval=WaitingApprovalDTO(plan=plan.plan, version=plan.version, waiting_on=plan.waiting_on,
                                                approved_by=plan.approved_by, asked_at=plan.asked_at,
                                                holding_up=plan.holding_up),
        ))
    if repo_root is None:
        out.extend(inbox_waiting.revision_items(db, owner, org_id=org_id))
    return out


def _visual_items(db: DB, repo_root: str | None,
                  waiting_plans: set[int | str]) -> tuple[list[InboxItemDTO], dict[str, tuple[str, str]]]:
    """Unread visuals and the question occurrences they replace."""
    from brindle import plans, visuals

    out = []
    questions = {}
    # An Approve held for the Library that couldn't be applied: the person was told nowhere else.
    refused = {r["plan_id"]: r["approve_refused"] for r in db.conn.execute(
        "SELECT p.id AS plan_id, COALESCE(p.approval_notice, s.approve_refused) AS approve_refused"
        " FROM plans p LEFT JOIN plan_shares s ON p.id=s.plan_id JOIN agents a ON a.id=p.root_id"
        " WHERE (p.approval_notice IS NOT NULL OR (s.approve_refused IS NOT NULL AND p.state='open'))"
        " AND a.dismissed_at IS NULL AND a.status <> 'done'")} if visuals.enabled() else {}
    pending = visuals.inbox_pending(db, repo_root)
    listed = {v["id"] for v in pending}
    pending += [v for v in (visuals.get(db, pid) for pid in refused.keys() - listed)
                if not repo_root or v["repo_root"] == repo_root]
    held = _held_plan_approvals(db) if any(v["kind"] == "plan" for v in pending) else set()
    for v in pending:
        if (v["id"] in held or v["id"] in waiting_plans) and v["id"] not in refused:
            continue
        root = db.get_agent(v["root_id"])
        if root is None or identity_lock.locked_by(root.id):
            continue
        visual_kind = "plan" if v["kind"] == "plan" else "visual"
        reason = refused.get(v["id"]) or ("asks you to choose" if v["options"] or v.get("choices")
                                          else f"{visual_kind} is ready")
        binding = visuals.inbox_question_binding(db, v)
        if binding:
            questions[v["id"]] = (root.id, binding[0])
        # Old plan dismissals did not record a revision, so applying one here could hide a new proposal.
        out.append(InboxItemDTO(kind="visual", reason=reason, detail=v["title"], created_at=int(v["updated_at"]),
                                request_id=str(v["rev"]),
                                visual_has_choice=bool(v["options"] or v.get("choices")),
                                held_tasks=plans.holding_count(db, root.id, v["id"]) if visual_kind == "plan" else None,
                                plan_writing=True if v.get("plan_state") == plans.WRITING else None,
                                visual_id=v["id"], visual_kind=visual_kind, visual_rev=None if v["id"] in refused else v["rev"],
                                agent_id=root.id, workspace_id=root.workspace_id, root_id=root.id))
    return out, questions


def _plan_offer_items(db: DB, repo_root: str | None, *, root_id: str | None = None) -> list[InboxItemDTO]:
    """brindle's one-time offer to plan a big goal first, answered Yes / Not now from here
    (POST /goal/plan-offer names the offer id, carried in request_id). Listed
    from the stored offer, not the live snapshot: a paused session keeps its offer."""
    from brindle import plans
    from brindle.pro import analysis_brief

    out = []
    roots = [root_id] if root_id is not None else [
        r["root_id"] for r in db.conn.execute("SELECT root_id FROM goal_doc_requests WHERE offer LIKE ? ORDER BY rowid",
                                             (plans.OFFER_OPEN + "%",))]
    for owner in roots:
        root = db.get_agent(owner)
        ap = db.get_autopilot(owner)
        ws = db.get_workspace(root.workspace_id) if root else None
        offer_id = plans.open_offer_id(ap.plan_offer) if ap else None
        if (offer_id is None or ws is None or (repo_root and ws.repo_root != repo_root)
                or identity_lock.locked_by(root.id)):
            continue
        milestones, repos, workers, text = autopilot.plan_offer_scope(db, root.id, ap)
        context = PlanOfferDTO(
            session_name=root.name or ap.goal or ws.name, goal=ap.goal or "", detail=ap.detail,
            milestones=[PlanOfferMilestoneDTO(title=m.title, verified=m.status == "passed")
                        for m in milestones], workers=workers, repos=repos,
            reasons=analysis_brief.offer_reasons(len(milestones), repos, text, workers))
        out.append(InboxItemDTO(kind="plan_offer", reason="This looks big: plan it first?",
                                detail=ap.goal, request_id=offer_id, agent_id=root.id,
                                workspace_id=ws.id, root_id=root.id, plan_offer=context))
    return out


PLAN_REVISION = "plan_revision_requested"


def _plan_revision_items(db: DB, repo_root: str | None) -> list[InboxItemDTO]:
    """A building session asks to change its plan (plan_revision_requests), answered in that session."""
    from brindle import plan_revision_requests

    out = []
    for r in plan_revision_requests.waiting(db, repo_root):
        root = db.get_agent(r["root_id"])
        if root is not None:
            out.append(InboxItemDTO(kind=PLAN_REVISION, reason="Asks to change the plan it's building",
                                    title=r["title"], detail=r["reason"], plan_id=r["plan_id"],
                                    plan_version=r["version"], request_id=r["id"], created_at=int(r["requested_at"]),
                                    agent_id=root.id, workspace_id=root.workspace_id, root_id=root.id))
    return _unlocked(out)


def _one_card_per_asked_plan(items: list[InboxItemDTO]) -> list[InboxItemDTO]:
    """While a plan's revision request shows, it is that plan's only card: its answer decides the others."""
    asked = {i.plan_id for i in items if i.kind == PLAN_REVISION}
    return [i for i in items if i.kind == PLAN_REVISION or not i.kind.startswith("plan_")
            or (i.plan_id or i.visual_id) not in asked] if asked else items


def _paused_plan_items(db: DB, repo_root: str | None) -> list[InboxItemDTO]:
    """"Building paused" cards: a new draft holds a building plan's queued work (plans.pause_notice)."""
    from brindle import plans

    return [item.model_copy(update={"held_tasks": plans.holding_count(db, item.root_id, item.visual_id)})
            if item.root_id and item.visual_id else item for item in _unlocked(plans.paused_inbox_items(db, repo_root))]


def _ship_ready_items(db: DB, repo_root: str | None, me: str | None) -> list[InboxItemDTO]:
    """"Ready to ship?": an approved plan whose work looks done (plan_ownership.ship_inbox_items)."""
    from brindle import plan_ownership

    return _unlocked(plan_ownership.ship_inbox_items(db, repo_root, me))


def _plan_approval_items(db: DB, repo_root: str | None, approvals: list[InboxItemDTO]) -> list[InboxItemDTO]:
    """A teammate approved a version of the person's own shared plan: ``approvals``
    (plans.approval_inbox_items, every repo's) of ``repo_root``'s sessions."""
    return _unlocked(i for i in approvals if not repo_root or db.get_workspace(i.workspace_id).repo_root == repo_root)


def _not_the_final(approvals: list[InboxItemDTO], review_items: list[InboxItemDTO]) -> list[InboxItemDTO]:
    """``approvals`` (oldest first) but the one that made a plan ready, while its "Signed off"
    card (``review_items``) shows: that card is the same approval, and the one to act on. The
    notice is back once the card goes (the plan is built, or no longer ready)."""
    ready = {i.doc for i in review_items if i.kind == inbox_team.SIGNED}
    final: dict[str, InboxItemDTO] = {}
    for i in approvals:
        if i.doc in ready and (i.doc not in final or (i.plan_version or 0) >= (final[i.doc].plan_version or 0)):
            final[i.doc] = i
    return [i for i in approvals if final.get(i.doc) is not i]


def _unlocked(items) -> list[InboxItemDTO]:
    """``items`` but another identity's sessions' (identity_lock): nothing of those is shown."""
    return [i for i in items if not identity_lock.locked_by(i.root_id)]


def _doc_items(db: DB, repo_root: str | None, shown: set[str]) -> list[InboxItemDTO]:
    """Unread requests survive a session leaving the sidebar, until dismissed."""
    workspaces = view.session_workspaces(db, repo_root)
    requests = defaultdict(list)
    for row in db.conn.execute(
            "SELECT r.*, a.workspace_id AS request_workspace FROM doc_requests r JOIN agents a ON a.id = r.agent_id"
            " WHERE a.workspace_id IN (SELECT value FROM json_each(?)) ORDER BY r.created_at, r.rowid",
            (json.dumps([ws.id for ws in workspaces]),)):
        requests[row["request_workspace"]].append(row)
    out = []
    for ws in workspaces:
        if ws.id not in requests:
            continue
        # A replacement was already resolved by the snapshot. Those still
        # shown (including deliberately concurrent workers) must stay current.
        current = ({a.id for a in view.current_agents(db.list_agents(ws.id), shown)}
                   if ws.kind == "worktree" else None)
        for r in requests[ws.id]:
            if (current is not None and r["agent_id"] not in current) or identity_lock.locked_by(r["agent_id"]):
                continue
            out.append(InboxItemDTO(kind="doc", reason=r["why"], detail=r["title"],
                                    request_id=r["id"], doc=r["doc_id"], section=r["section"],
                                    agent_id=r["agent_id"], workspace_id=ws.id,
                                    root_id=autopilot.root_of(db, r["agent_id"])))
    return out


def _my_sub(expected_org: str | None = None, expected_sub: str | None = None) -> str | None:
    return _my_identity(expected_org, expected_sub)[0]


def _my_identity(expected_org: str | None, expected_sub: str | None) -> tuple[str | None, str | None]:
    """The account and organization from one verified entitlement."""
    from brindle.pro import license

    try:
        ent = license.current(refresh=False)
        if expected_org is not None or expected_sub is not None:
            if not expected_org or not expected_sub or (ent.org_id, ent.sub) != (expected_org, expected_sub):
                return None, None
            return ent.sub, expected_org
        return ent.sub, ent.org_id
    except Exception:  # noqa: BLE001 - the inbox must still load without Pro
        return None, None


def _held_plan_approvals(db: DB) -> set[str]:
    return {r["plan_id"] for r in db.conn.execute(
        "SELECT s.plan_id FROM plan_shares s JOIN plans p ON p.id=s.plan_id"
        " WHERE p.state='open' AND json_extract(s.approve_wanted,'$.rev')=p.rev")}


def _new_plan_objections(db: DB, plan_id: str, owner: str, doc_id: str, gate: dict) -> bool:
    """An old thread can still block the build after a new proposal addresses it."""
    from brindle.plan_docs import PERSON, TEAMMATE
    from brindle.plans import CHANGES
    from brindle.pro.shared_docs import SENDING

    objectors = {sub for r in gate["reviewers"] if r["required"] and r["status"] == CHANGES
                 for sub in ([r["sub"]] if r["sub"] else r["changes_by"])}
    authors = {PERSON if sub == owner else TEAMMATE + sub for sub in objectors}
    return any(r["author"] in authors and not inbox_team.change_was_handled(db, owner, doc_id, r["remote_id"])
               for r in db.conn.execute(
                   "SELECT t.author, link.remote_id FROM plan_threads t LEFT JOIN plan_share_threads link"
                   " ON link.plan_id=t.plan_id AND link.local_id=t.id AND link.remote_id>=0 WHERE t.plan_id=?"
                   " AND t.parent_id IS NULL AND t.status='open' AND t.question=0"
                   " AND t.rev >= COALESCE((SELECT MAX(rev) FROM plan_revisions WHERE plan_id=? AND source='proposal'), 0)"
                   " AND t.id NOT IN (SELECT local_id FROM plan_share_threads"
                   " WHERE plan_id=? AND remote_id<0 AND status<>?)",
                   (plan_id, plan_id, plan_id, SENDING)))


def _superseded_team_change(db: DB, owner: str, item: InboxItemDTO) -> bool:
    """Reconcile the cached feed with this account's handling of the exact objection."""
    from brindle import plans

    if inbox_team.change_was_handled(db, owner, item.doc, item.thread_id):
        return True
    row = db.conn.execute(
        "SELECT p.root_id, p.state, a.dismissed_at, a.status AS session_status, t.rev, t.status,"
        " (SELECT MAX(rev) FROM plan_revisions WHERE plan_id=p.id AND source='proposal') AS proposal_rev"
        " FROM plan_shares s JOIN plans p ON p.id=s.plan_id JOIN agents a ON a.id=p.root_id"
        " LEFT JOIN plan_share_threads link ON link.plan_id=p.id AND link.remote_id=?"
        " LEFT JOIN plan_threads t ON t.id=link.local_id"
        " WHERE s.doc_id=? AND s.owner=?", (item.thread_id, item.doc, owner)).fetchone()
    if row is None:
        # The Library can acknowledge the unshare before the feed refreshes.
        return db.conn.execute(
            "SELECT 1 FROM inbox_dismissed WHERE key=?"
            " UNION ALL SELECT 1 FROM plan_unshares WHERE doc_id=? AND owner=?",
            (withdrawn_plan_changes_key(owner, item.doc), item.doc, owner)).fetchone() is not None
    if identity_lock.locked_by(row["root_id"]):
        return False
    if row["state"] not in plans.HOLDING or row["dismissed_at"] is not None or row["session_status"] == "done":
        return True
    # The feed can announce a new thread before the plan sync links it.
    if row["rev"] is None:
        return False
    return row["status"] != "open" or row["rev"] < (row["proposal_rev"] or 0)


def _team_items(db: DB, owner: str | None, progress_docs: set) -> list[InboxItemDTO]:
    """Omit aggregate sign-off progress already shown by the shelf or approval notices."""
    if owner is None:
        return []
    return [item for item in inbox_team.items(owner, db)
            if not (item.kind == inbox_team.PROGRESS and item.doc in progress_docs)
            and (item.kind != inbox_team.CHANGES or not _superseded_team_change(db, owner, item))]


def _unsent_items(db: DB, owner: str | None) -> list[InboxItemDTO]:
    """What ``owner`` wrote and could not send before being removed from the conversation: one row each,
    to copy or discard (``request_id`` is its outbox key, ``detail`` the server's reason)."""
    if owner is None:
        return []
    from brindle import plan_outbox

    out = []
    for row in plan_outbox.unsent_removed(db, owner):
        org, _, conv = row["doc"].partition("/")
        key = f"chat-unsent:{conv}:{row['client_id']}"
        out.append(InboxItemDTO(
            kind="chat_unsent", reason="Not sent", item_key=key, read=True, request_id=row["client_id"],
            detail=row["code"], excerpt=plan_outbox.unsent_text(row),
            chat=ChatInboxDTO(key=key, org=org, conv=conv, root=row["body"].get("root") or None, waiting=True)))
    return out


def _review_items(db: DB, repo_root: str | None, me: str | None = None) -> list[InboxItemDTO]:
    """Cards for shared design docs, derived from the stored review state so
    they clear on their own once acted on: "review_requested" while the
    Library's queue asks this account (pro/review_queue);
    "changes_requested" / "signed_off" for the author while the plan is
    open for review. Each opens the doc (``doc`` = the Library's id)."""
    from brindle import plans

    if me is None:
        me = _my_sub()
    if me is None:
        return []
    out = []
    links: dict[str, dict] = {}     # a doc this machine has a live plan for: what enriches its queue card
    decision_counts: dict[str, int] = {}
    for r in db.conn.execute("SELECT plan_id, doc_id, owner, approve_wanted FROM plan_shares WHERE doc_id IS NOT NULL"):
        try:
            p = plans._row(db, r["plan_id"])
        except Exception:  # noqa: BLE001 - a plan that went away or a bad row is skipped, not shown raw
            continue
        root = db.get_agent(p["root_id"])
        ws = db.get_workspace(root.workspace_id) if root else None
        if root and identity_lock.locked_by(root.id):
            continue        # another identity's session: no local link or feedback (the queue is the person's own)
        if p["state"] not in plans.HOLDING or (repo_root and ws and ws.repo_root != repo_root):
            continue
        link = {"doc": r["doc_id"], "request_id": p["id"], "agent_id": root.id if root else None,
                "workspace_id": ws.id if ws else None, "root_id": root.id if root else None}
        links[r["doc_id"]] = {**link, "title": plans._title(p["markdown"])}
        decision_counts[r["doc_id"]] = len(p["decisions"])
        # A redirected plan's gate stays closed while the supervisor revises it.
        if r["owner"] == me and p["state"] == "open":
            found = plans.gate(db, p)
            state = found and found["state"]
            if state == plans.CHANGES and _new_plan_objections(db, p["id"], me, r["doc_id"], found):
                out.append(InboxItemDTO(kind="changes_requested", reason="Changes requested",
                                        detail=links[r["doc_id"]]["title"], **link))
            elif state == "ready" and found["has_sign_off"] and json.loads(r["approve_wanted"] or "{}").get("rev") != p["rev"]:
                out.append(InboxItemDTO(kind="signed_off", reason="Signed off",
                                        detail=links[r["doc_id"]]["title"], **link))
    # Who is asked to review is the Library's per-person queue, for every doc
    # (a plan here only adds the session link): it clears when the item leaves.
    from brindle.pro import review_queue

    for q in review_queue.waiting(me):
        link = links.get(q["doc_id"]) or {"doc": q["doc_id"]}
        # Who asked, and whether it was read, is the team feed's; before the feed
        # has been read, the queue's design author stands in for the sender.
        fed = inbox_team.review_row(me, q["doc_id"]) or {}
        count = fed.get("decision_count")
        if count is None:
            count = q.get("decision_count")
        if count is None:
            count = decision_counts.get(q["doc_id"])
        out.append(InboxItemDTO(kind="review_requested", reason="Review requested",
                                decision_count=count,
                                from_person=fed.get("sender") or inbox_team.person(q.get("author")),
                                item_key=fed.get("key"), read=fed.get("read"), created_at=fed.get("created_at") or None,
                                detail=link.get("title") or q["title"], **{k: v for k, v in link.items() if k != "title"}))
    return out


def request_doc_read(db: DB, agent: Agent, doc: int | str, why: str, section: str | None = None) -> str:
    """Keep a session's explicit reading request until the person dismisses it."""
    from brindle import knowledge

    identity_lock.ensure(agent)
    why = why.strip()
    if not why or len(why.splitlines()) != 1:
        raise ServiceError("invalid", "why must be one nonempty line")
    ws = db.get_workspace(agent.workspace_id)
    if isinstance(doc, str):
        from urllib.parse import quote

        from brindle.pro import analysis_docs, auth

        load_repo_config(ws.repo_root)   # apply the repo's air-gap setting before any request
        try:
            title = analysis_docs.api("GET", f"/analysis-docs/{quote(doc, safe='')}").get("title")
        except (auth.AuthError, RuntimeError) as e:
            raise ServiceError("invalid", str(e)) from e
    else:
        found = db.conn.execute(
            "SELECT d.title FROM kb_docs d JOIN kb_sources s ON s.id = d.source_id"
            " WHERE d.id = ? AND NOT d.tombstoned AND s.repo_key = ?",
            (doc, knowledge.repo_key(ws.repo_root))).fetchone()
        if found is None:
            raise ServiceError("not_found", f"no document {doc} in this session's repo", 404)
        title = found["title"]
    request = uuid.uuid4().hex
    with db.tx() as c:
        c.execute("INSERT INTO doc_requests (id, agent_id, doc_id, title, section, why, created_at)"
                  " VALUES (?, ?, ?, ?, ?, ?, ?)", (request, agent.id, doc, title, section, why, time.time()))
    bus.publish_agent(db, "doc.requested", agent.id, request_id=request)
    return request


def dismiss_doc_read(db: DB, request: str) -> dict:
    row = db.conn.execute("SELECT agent_id FROM doc_requests WHERE id = ?", (request,)).fetchone()
    if row is None:
        raise ServiceError("conflict", "document request is no longer waiting", 409)
    identity_lock.ensure(db.get_agent(row["agent_id"]))
    with db.tx() as c:
        c.execute("DELETE FROM doc_requests WHERE id = ?", (request,))
    bus.publish_agent(db, "doc.dismissed", row["agent_id"], request_id=request)
    return {"dismissed": request}


# -- permission requests ---------------------------------------------------------------------


@dataclass
class Pending:
    """A permission request ``agent`` waits on, and what answering it needs."""
    via: str                                 # "hook" or "prompt", as PermissionDTO.via; "pane": a
                                             # worker's own prompt, read by worker_prompts (dto.via
                                             # "pane" when brindle can answer it, else "prompt")
    row: dict | None                         # the hook's permission_requests row ("hook" only)
    request: permissions.Request | None
    suggestions: list | None                 # Claude Code's own "always allow" updates
    dto: PermissionDTO


def _answerable(agent: Agent, p: Pending) -> bool:
    """Whether answer_permission would take ``p`` (HOLDS.claim's conditions): a
    hook-held request whose answer is already claimed, or whose digest differs
    from the one its hook registered, is refused, so it isn't listed. A
    request at the CLI's own prompt stays, as a terminal-only card."""
    if p.via != "hook":
        return True
    hold = HOLDS.held(agent.id, p.dto.request_id)
    return hold is not None and hold.answerable(p.dto.digest)


def _always_rule(req: permissions.Request | None, suggestions: list | None, repo_root: str | None) -> str | None:
    """What allow-always writes when brindle's hook takes the answer, or
    None when no rule could cover the request: Claude Code's suggested
    updates (it applies them itself), else brindle's own exact allow rule."""
    if suggestions:
        return f"Claude Code's own rule: {permissions.describe_updates(suggestions)}"
    pattern = permissions.learnable_pattern(req) if req else None
    if pattern is None:
        return None
    off = repo_root is not None and load_repo_config(repo_root).permission_policy != "on"
    return (f"brindle's permission rule: allow {pattern[0]} exact {pattern[1]!r}"
            + (" (applies once permission_policy is on)" if off else ""))


def _hold_note(provider: str, hold_until: float | None) -> str | None:
    """How the hold reads for the person: "waiting for you" while more than
    an hour is left, else how long, and what happens then."""
    if hold_until is None:
        return None
    left = hold_until - time.time()
    if left > 3600:
        return "waiting for you"
    then = "it goes to the agent's terminal" if provider in PROMPT_AFTER_HOLD else "it is refused"
    return f"answer within {max(1, round(left / 60))} min, or {then}"


def _prompt_wording(screen: str) -> str:
    """The last lines of the CLI's prompt, redacted, to show the person."""
    lines = [BOX.sub("", ln) for ln in prompt_answer._tail(screen)]
    return prompt_answer.redact("\n".join([ln for ln in lines if ln][-WORDING_LINES:]))


def _closed(agent: Agent) -> bool:
    return agent.status in ("done", "paused") or view.past_worker(agent)


def drop_orphan_requests(db: DB, agent: Agent) -> None:
    """Remove a non-Claude agent's hook-held request rows whose hold is gone
    (the CLI cancelled the call and its hook died): nothing pairs with them.
    Claude's are kept (agents.note_permission_outcome)."""
    if agent.provider == "claude":
        return
    # Rows before holds: a hook registers its hold before it records its row, so
    # every row read here already has its hold in the snapshot taken after.
    rows = db.permission_requests_of(agent.id)
    live = {h.request_id for h in HOLDS.of_agent(agent.id)}
    for row in rows:
        if row["channel"] in ("hook", "supervisor") and row["tool_use_id"] not in live:
            db.writer.pop_permission_request(agent.id, lambda r, t=row["tool_use_id"]: r["tool_use_id"] == t)


def pending_permissions(db: DB, agent: Agent, *,
                        pane_questions: dict[str, worker_prompts.Prompt] | None = None,
                        reconcile_requests: bool = True, screen: str | None = None) -> list[Pending]:
    """The permission requests ``agent`` waits on: every one the daemon holds
    for a hook of its now, oldest first (each with its ``request_id``, the
    digest of the exact request and suggested rule it shows, and when the
    hold ends), else the one at its CLI's own prompt on screen,
    terminal-only. A row alone is no request: anything can write one, and
    one whose hold is gone (lapsed, ended, the agent closed) is shown as
    the CLI's own prompt's from then on."""
    if _closed(agent):
        HOLDS.drop_agent(agent.id)      # closed: nothing of its can be answered any more
    live = {h.request_id: h for h in HOLDS.of_agent(agent.id)}
    out, supervised = [], False
    for row in db.permission_requests_of(agent.id):
        row = dict(row)
        hold = live.get(row["tool_use_id"])
        if hold is None:
            if reconcile_requests and row["channel"] in ("hook", "supervisor"):
                if agent.provider == "claude":
                    # Kept: its PostToolUse pairs with it (agents.note_permission_outcome).
                    db.writer.update_permission_request(agent.id, row["tool_use_id"], channel="prompt")
                else:
                    drop_orphan_requests(db, agent)
            continue
        if hold.with_supervisor(row["channel"], HOLDS.clock()):
            supervised = True   # its supervisor's to answer first (brindle.permission_routing)
            continue
        req = permissions.Request.from_dict(json.loads(row["request"]))
        suggestions = json.loads(row["suggestions"]) if row["suggestions"] else None
        ws = db.get_workspace(agent.workspace_id)
        # A native worker's loop reads its profile's permissions, not brindle's rules.
        rule = None if agent.provider == "native" else _always_rule(req, suggestions, ws.repo_root if ws else None)
        choices = [PermissionChoiceDTO(choice="allow_once", label="Allow once"),
                   *([PermissionChoiceDTO(choice="allow_always", label="Allow always", rule=rule)] if rule else []),
                   PermissionChoiceDTO(choice="deny", label="Deny")]
        out.append(Pending("hook", row, req, suggestions, PermissionDTO(
            via="hook", request_id=row["tool_use_id"], tool=req.tool, kind=req.kind, target=req.target(),
            digest=permissions.request_digest(row["request"], row["suggestions"]), choices=choices,
            hold_until=hold.hold_until, hold_note=_hold_note(agent.provider, hold.hold_until),
            terminal_prompt_visible=TERMINAL_PROMPT_VISIBLE.get(agent.provider) and not request_subagent(row))))
    # A request with its supervisor, or one its hook hasn't said whose it is, shows at the CLI's own
    # prompt too: not the person's yet.
    if out or supervised or not agent.tmux_window or _closed(agent) or agents.hook_deciding(db, agent):
        return out
    if screen is None:
        try:
            screen = tmux.capture(agent.tmux_window, lines=60, server=agents.server_of(agent))
        except tmux.TmuxError:
            return []
    stage = worker_prompts.route(db, agent, screen)
    # Keep the structured question from the same screen, before adding wording and options.
    # Supervisors have no routing stage, but can also be waiting at a menu.
    prompt = None
    if stage is not None or (pane_questions is not None and not agent.parent_id):
        prompt = worker_prompts.current(db, agent, screen)
    if pane_questions is not None and stage in (None, "person") and prompt and prompt.kind in ("question", "menu"):
        pane_questions[agent.id] = prompt
    if stage is not None:
        # A worker's own prompt: the rules', then its supervisor's (worker_prompts.route).
        # The person gets a permission only, in a sentence; anything else is the "waiting" item's.
        if stage not in ("person", "hook") or prompt is None or prompt.kind != "permission":
            return []
        # The app shows ``wording`` beside the worker's name; ``detail`` (items) is the whole sentence.
        pressable = stage == "person" and prompt.keys
        req = permissions.Request(agent.provider, "bash" if prompt.action == "run" else "other",
                                  "Bash" if prompt.action == "run" else "Tool", command=prompt.target or None)
        return [Pending("pane", None, req, None, PermissionDTO(
            via="pane", request_id=prompt.request_id, tool=req.tool, kind=req.kind, target=prompt.target or None,
            digest=prompt.key, wording=worker_prompts.predicate(prompt, width=None),
            # A prompt brindle can't press (its keys unknown, or its hook's request ended there): its terminal.
            terminal=None if pressable else TERMINAL,
            choices=[PermissionChoiceDTO(choice="allow_once", label="Allow"),
                     PermissionChoiceDTO(choice="deny", label="Deny")] if pressable else []))]
    if not get_provider(agent.provider).tool_permission(screen):
        return []
    return [Pending("prompt", None, None, None,
                    PermissionDTO(via="prompt", wording=_prompt_wording(screen), terminal=TERMINAL))]


def _until(done: Callable[[], bool], seconds: float | None = None) -> bool:
    deadline = time.monotonic() + (CONFIRM_SECONDS if seconds is None else seconds)
    while not done():
        if time.monotonic() >= deadline:
            return False
        time.sleep(STEP_SECONDS)
    return True


def _write_rule(req: permissions.Request) -> None:
    """Allow-always through the hook with no rule from Claude Code: brindle's
    exact allow rule, written once the hook has consumed the answer (it was
    allowed this time), so an answer that never reaches the hook writes
    nothing, and nothing is ever taken back (another request may rely on
    the same rule)."""
    from brindle import antigravity

    permissions.add_rule(*permissions.learnable_pattern(req), "allow")
    antigravity.resync_permissions()


def answer_permission(db: DB, agent_id: str, request_id: str | None, digest: str | None, choice: str) -> dict:
    """Answer the permission request ``request_id`` brindle's hook holds for
    ``agent_id``, exactly as the app showed it (``digest``: an answer to any
    other request, or to one that differs from what the hook registered with
    the daemon, is refused), with ``choice`` (allow_once, allow_always or
    deny), the person's own from the app. The answer goes to the hook only
    through the daemon's hold (brindle.daemon.holds), never the database.

    The hold is claimed first, so a second answer, a retry, or an answer
    racing the hook's window gets a 409 and changes nothing; it succeeds
    only once the hook consumed the answer, and only then does allow-always
    write brindle's rule (the hook is allowed this time either way). ``choice`` "terminal"
    ends the hold instead, so the CLI's own prompt asks (the app's "answer
    in the terminal instead"). A request at the CLI's own prompt is refused
    (409): no key is ever typed into it. Says what rule allow-always wrote,
    and whether the hook took the answer."""
    if choice not in (*CHOICES, RELEASE):
        raise ServiceError("invalid", f"choice must be one of {', '.join((*CHOICES, RELEASE))}")
    agent = db.get_agent(agent_id)
    if agent is None:
        raise ServiceError("not_found", f"no agent {agent_id}", 404)
    identity_lock.ensure(agent)
    asking = pending_permissions(db, agent)
    pane = next((p for p in asking if p.via == "pane"), None)
    if pane is not None and not pane.dto.choices:
        raise ServiceError("conflict", f"{agent_id}'s request {TERMINAL}", 409)
    if pane is not None:
        # Codex's own escalation prompt: answered in its pane, only while it shows exactly this request.
        if pane.dto.request_id != request_id or pane.dto.digest != digest:
            raise ServiceError("conflict", f"{agent_id} isn't waiting on that request, as shown, any more: "
                                           "fetch the inbox again", 409)
        if choice not in ("allow_once", "deny"):
            raise ServiceError("conflict", f"{agent_id}'s request offers no {choice}", 409)
        if not worker_prompts.answer(db, agent, request_id, choice):
            raise ServiceError("conflict", f"{agent_id}'s request was answered or withdrawn meanwhile: "
                                           "fetch the inbox again", 409)
        bus.publish_agent(db, "permission.answered", agent.id, request_id=request_id, choice=choice,
                          via="pane", cleared=True)
        return {"choice": choice, "via": "pane", "cleared": True, "rule": None}
    if any(p.via == "prompt" for p in asking):
        raise ServiceError("conflict", f"{agent_id}'s request {TERMINAL}", 409)
    # The one the person answers, by its id: an agent can hold several at once.
    pending = next((p for p in asking if p.dto.request_id == request_id), None)
    if pending is None or pending.dto.digest != digest:
        raise ServiceError("conflict", f"{agent_id} isn't waiting on that request, as shown, any more: "
                                       "fetch the inbox again", 409)
    offered = next((c for c in pending.dto.choices if c.choice == choice), None)
    if offered is None and choice != RELEASE:
        raise ServiceError("conflict", f"{agent_id}'s request offers no {choice}", 409)
    if not HOLDS.claim(agent.id, request_id, digest, choice):
        raise ServiceError("conflict", f"{agent_id}'s request was answered, went to its own prompt, or isn't "
                                       "the one its hook holds: fetch the inbox again", 409)
    try:
        if not HOLDS.release(agent.id, request_id):
            raise ServiceError("conflict", f"{agent_id}'s request went to its own prompt before it "
                                           "was answered: nothing was written; answer it in its terminal", 409)
        # Delivered only once its hook consumed it; until the hold leaves another way
        # (expired, ended, dropped), which its lease bounds.
        _until(lambda: HOLDS.outcome(request_id) is not None, seconds=LEASE_SECONDS + CONFIRM_SECONDS)
        if HOLDS.outcome(request_id) != "consumed":
            raise ServiceError("conflict", f"{agent_id}'s request was no longer held when its answer was ready "
                                           "(it expired or went to its own prompt): nothing was written; "
                                           "answer it in its terminal", 409)
    except BaseException:
        HOLDS.unclaim(agent.id, request_id)
        raise
    if choice == "allow_always" and not pending.suggestions:
        _write_rule(pending.request)    # only now: the hook allowed it this time
    bus.publish_agent(db, "permission.answered", agent.id, request_id=request_id, choice=choice,
                      via="hook", cleared=True)
    return {"choice": choice, "via": "hook", "cleared": True,
            "rule": offered.rule if choice == "allow_always" else None}
