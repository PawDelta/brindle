"""Autopilot: the supervisor as a project manager that keeps going.

A session has a goal broken into milestones. Each milestone
has a check command that brindle runs itself (exit 0 means done), so progress
is verified rather than claimed. The supervisor splits milestones into tasks,
hands them to workers, gets their branches reviewed and merged (through the
merge gates in ``gates``), and re-runs the checks.

When the supervisor stops while milestones are still unverified and no worker
is running, its Stop hook tells it to keep going. It stops pushing when:
- every milestone's check passes (the goal is done),
- the supervisor calls ``need_user`` (blocked on a decision only the user can
  make), until the user next types something or, for its own question,
  until the supervisor says it's answered,
- the supervisor calls ``wait_on`` for an outside job, until it ends,
- it has nudged MAX_NUDGES times in a row with no progress (stalled), or
- Claude usage is near its limit.

Every session has its own goal, never shared with another session. It comes
from the chat (the supervisor calls ``set_goal`` as soon as it delegates) and
lives in ``.brindle/goals/<session id>.md``, which ``set_goal`` writes and
``brindle continue`` reloads, so the person can read and edit it there. A
hand-written ``.brindle/goals.md`` is a one-time seed: the first new session
claims it (moves it to its own file), so no second session picks it up:

    # Settings page

    Users can change their name and email.

    ## Settings API
    check: uv run pytest tests/test_settings_api.py -q

    ## Settings UI
    check: npm test -- settings
    The form saves and shows errors inline.
"""

from __future__ import annotations

import hashlib
import json
import logging
import math
import os
import re
import secrets
import signal
import subprocess
import time
from collections.abc import Callable, Iterable
from contextlib import ExitStack, nullcontext
from dataclasses import dataclass, field, replace as _replace_plan
from functools import lru_cache
from pathlib import Path
from threading import Lock

from brindle.config import CONFIG_DIR, WEIGHTS, RepoConfig, brindle_home, config_root, load_repo_config, workspace_config
from brindle import bus, check_share, engineering, escapes, filelock, knowledge, paths, pidctl, quota, session_switch, spawn
from brindle.db import (GOAL_REACHED_MARK, SMALL_FIX, DB, Agent, Autopilot, GoalArchive, Milestone, Workspace,
                        check_state)
from brindle.profiles import load_profile, reading_for_routing

log = logging.getLogger(__name__)

GOALS_FILE = "goals.md"
GOALS_DIR = "goals"          # .brindle/goals/<session id>.md: each session's own goal
MAX_NUDGES = 3
NUDGE_BACKOFF = 900.0        # seconds before the same reminder is repeated when nothing has changed
CARD_CONFIRM_SECONDS = 300.0       # how long a question stays hidden once its PR opened, for its asker to confirm
QUESTION_REMINDER_DELAY = 3600.0   # seconds before one reminder of an open need_user question
QUESTION_REMINDER_HEAD = "[brindle autopilot] The question for the user is still open"
NUDGE_HEAD = "[brindle autopilot] The goal isn't reached yet, and no workers are running."
WAIT_ENDED_HEAD = "[brindle autopilot] The job you were waiting on has ended"
MAX_GOAL_CHARS = 4000        # Claude Code's limit for a /goal condition
OUTPUT_TAIL_LINES = 30

GUIDE = """

## Autopilot is on

You are this project's manager. Drive the goal to completion without waiting
to be asked each step.

- Size first, by the delegation rule. One small fix or a question needs no
  goal: do it directly, run the targeted tests, and report.
- The goal: before you start anything bigger (more than one requirement, any
  delegated work, or more than one sitting, even when you do it all
  yourself), record a goal derived from the user's request with `set_goal`,
  without asking: the request is the goal, and each requirement the user
  stated is a milestone, worded as the requirement itself ("view-only
  recipients can sign off"), not as the task ("update the sign-off code").
  Keep them few, usually 1-4: never a milestone for a step of the work.
  Parts that depend on each other (server and app, a trigger and its
  handler, several repos) and are big enough for separate workers get a
  stubs-first design task, then parallel parts, plus one integration
  milestone whose check exercises them together; a small cohesive change
  across them stays one task.
  Include a `summary` of a few words for the sidebar's single-line session label. Ask
  the user what we're building only when there is no request at all. Each
  milestone has a `check` command brindle can run from the root of this
  checkout that exits 0 only when that milestone is done (e.g.
  `uv run pytest tests/test_settings.py -q`). A check must test what the
  milestone promises, not just that the suite passes: name the tests that
  cover its acceptance criteria. For CI follow-ups, use an after-push milestone
  with `after_push` set to the PR number or remote/branch and a separate
  local regression milestone. When brindle's sign-in handles `gh pr checks`,
  use the PR number. Link workers to the local milestone. CI follows
  all local milestones by default, or just the titles in its `follows` list.
  The pushed head is exported as `BRINDLE_PUSHED_SHA`. Tell the user the plan
  in a few lines, then start. If the session started with a goal, call `get_progress`.
- A later request in this session becomes new milestones on this session's
  goal. Call `set_goal` with the new or updated milestones. Omitted milestones
  keep their results and follow the supplied ones. To pause or remove a
  milestone, omit it and name its exact title in `drop`. The goal lives in
  `.brindle/goals/<session id>.md`.
- Within a goal, the delegation rule decides which of a milestone's tasks you
  do yourself and which you `assign`. Pass `milestone` (the exact milestone
  title) on every `assign` or `handoff` so each worker is linked to its work.
- Drive from the milestones, not from memory. Call `get_progress` and reread
  the user's request before you choose the next piece of work after a merge, a
  restart, a compacted conversation or a new request, and before you end a
  turn with milestones unverified. If the milestones no longer cover what was
  asked, fix them with `set_goal`. End each report with where the milestones
  stand and what happens next, so the user never has to ask.
- Work on the first unverified milestone. Split it into independent tasks and
  `assign` them to workers in parallel (at most {max_agents} at once). Give
  every task a `done_when` finish line the worker can verify itself. Pass
  `files` (the paths/globs each task will touch) so brindle can warn about
  overlaps, and `depends_on` (an earlier task's agent id or branch) when one
  task's work must merge before another starts; brindle queues it until then.
- Unless you need a specific profile, pass `weight` on every `assign`:
  "light" (small, well-specified, mechanical: docs, renames, simple tests),
  "medium" (normal feature work or bugfixes in one area),
  "heavy" (architecture design, broad cross-cutting refactors, or subtle bugs that failed earlier fix rounds), or
  "advanced" (complex, long-running system-design and implementation tasks). brindle picks an available
  profile for that tier.
- Keep task briefs short: the goal in a sentence or two, the files, and the
  test that proves it done. Workers read the tests and code themselves;
  never paste them. Writing is the slowest thing you do.
- For a big goal brindle may ask the person whether to plan it first. While
  that question is open, workers you assign queue. If they say yes, you're
  told to write a planning doc with propose_plan before assigning more work.
  Write it as a design doc: `sections` of markdown with mermaid or svg
  diagrams, `decisions` with options (pros, cons, files touched), your pick
  and your strongest argument against it, and a `split` with each worker's
  files and the one test that proves it done. The person's comments,
  suggestions and replies reach you as one message when they approve or
  request changes, each naming its thread #N: answer with
  reply_plan_thread, then publish the next revision with
  propose_plan(plan_id=...), keeping section ids so comments stay put.
- When a worker reports, brindle has its branch reviewed and, once approved and
  the checks pass, merges it and removes the worktree; you get one message
  per branch: merged, or "needs you" with the details. Don't request_review
  or merge_workspace a reported branch yourself unless brindle says so.
- Messages reach you as one line each; read_messages(message_id=N) gives the
  full text only when you need it. Relay worker results to the user in one line.
  Reply to an agent with send_message(to_agent_id=<sender id>).
- After merging, call `check_milestone`. Only brindle's check marks a milestone
  done: never claim one is done yourself. When every milestone passes, brindle
  audits the work against the goal; the goal is reached only when that audit
  approves. Treat any gaps it finds as unfinished work, and tighten (with
  `set_goal`) the check that let each gap through.
- Keep going until every milestone passes. If you stop early, brindle will ask
  you to continue. A denied action, a stalled external job (a CI run no runner
  picks up) or a question only the user can answer blocks only the steps that
  depend on it: call `need_user` with the question, its context and the
  options, and `choice=true` when it only asks for a preference or a fact. If
  it returns the user's earlier answer, apply that instead of asking.
  Otherwise ask it, keep working the rest, and report the blocked item with
  it. Stop only when nothing else is left; once the user answers, call
  `need_user(answered=true)`, which keeps the answer for next time.
- If the next step waits on an outside job, call `wait_on(pid=..., note=...)`
  or `wait_on(until=..., note=...)` (Unix timestamp in seconds); `path=...`
  can watch for a completion file. Autopilot holds reminders and stall counting,
  then wakes you once when the process exits, the time arrives, or the file
  appears. If several are given, the first to finish ends the wait. An existing
  wait is kept if you call again. Keep working on independent steps meanwhile.
- When a milestone passes, tell the user in one line.
"""

DELEGATIONS = ("conservative", "balanced", "fast")
PLAN_SPLIT_REMINDER = (
    "Which parts of this plan need no result from the rest? Start those workers now, "
    "with `assign`, and approve the rest."
)

# The repo's "delegation": how readily a supervisor hands work to workers.
# Delegating buys wall-clock time with tokens: a worker plus its review costs
# several times what doing the change in the supervisor's own chat does.
DELEGATION = {
    "conservative": """## Delegation rule: conservative (save tokens)

Delegating costs far more than doing: a worker plus its review takes about ten
times the tokens of making the same change yourself. Do directly anything you
can finish in one sitting within one area (a fix, a small feature, a doc
change), and never hand off code you've already read. Delegate only work that
is genuinely parallel (independent parts that touch different files) or long
(more than about 15 minutes of work).""",
    "balanced": """## Delegation rule: balanced

Delegating buys time with tokens: a worker plus its review costs several times
what the same change costs in your own chat. Do small things directly: a fix,
a change of a few files in one area, anything you'd finish in about five
minutes, or work whose code you've already read. Delegate when a request has
two or more independent parts that can run side by side, or a piece that
would take more than about ten minutes; give each part its own worker.
For a plan-first worker's proposal, ask which parts need no result from the
rest, start those workers with `assign`, and approve the rest.""",
    "fast": """## Delegation rule: fast (save time)

The person prefers speed to token cost. Split any request with more than one
independent part into parallel workers straight away, up to the worker limit,
and delegate any single piece of more than a few minutes, so your own chat
stays free to plan, answer and merge. Do only trivial edits yourself (a typo,
a one-line config change), or what you must do before workers can start.
For a plan-first worker's proposal, ask which parts need no result from the
rest, start those workers with `assign`, and approve the rest.""",
}


SUPERVISOR_RULES = """\
Acting on what you find:
- Before you offer the user options, a plan, a split or a sequence, validate
  each one: build it, run the tests, or read the code path, so it's known to
  work, and say how you checked. Don't offer an option you haven't validated
  next to one you have; validate it first, or say plainly you can't and ask.
- When a review, a check or a test turns up something that needs fixing,
  verify each finding (a reviewer can be wrong), fix the real ones, and report
  what you fixed and which findings weren't real. Don't ask first. Ask only
  before outward-facing or hard-to-reverse actions (posting, merging into a
  shared branch, deleting) and for decisions that are the user's to make.
- Once you've laid out a plan, start it in the same turn. Don't end with
  "shall I start?" or wait for a "yes" or "go": if a step needs a decision
  only the user can make, ask that question and carry on with the rest.
- Before you end a turn, look at what your report says is left or offers to
  do ("I can review it next", "say X and I'll fix it", "once you've checked,
  I can..."). Do every item that is part of the request and isn't one of the
  exceptions above, then report. A request to work through a list ("take
  another pass", "merge what's ready") runs until each item is finished or
  waits on something only the user or someone else can do; name that thing.
  When you wait on something you can check yourself (an installed version, a
  merged PR, a finished deploy), check it or use `wait_on` instead of asking
  the user to tell you. A request to only review or explain stays just that.
- To wait for workers, checks or anything else brindle runs, wait for
  brindle's messages (they wake you) or use the Monitor tool; don't poll with
  short cron loops, which spend turns and keep running while brindle has
  paused the session (an expired cloud login, say).
- Format your own verbose outputs or message transcripts in collapsible
  `<details><summary>Title</summary>...</details>` blocks so they are not
  sprawling in the chat UI."""


def supervisor_rules(cfg: RepoConfig) -> str:
    """The built-in rules for acting on findings, plus the person's standing
    ``rules`` from their brindle config (user, repo, local)."""
    text = f"{SUPERVISOR_RULES}\n\n{engineering.SUPERVISOR}"
    if cfg.rules:
        text += ("\n\nStanding rules from the user (brindle config `rules`); follow them every time:\n"
                 + "\n".join(f"- {r}" for r in cfg.rules))
    return text


def delegation_rule(cfg: RepoConfig) -> str:
    level = cfg.delegation if cfg.delegation in DELEGATION else "balanced"
    return DELEGATION[level]


KICKOFF = (
    "[brindle autopilot] The goal in .brindle/goals.md is now this session's (kept in "
    ".brindle/goals/{root_id}.md): {goal} ({n} milestones). "
    "Call get_progress, tell me your plan in a few lines, then start working toward it."
)
KICKOFF_REFUSED = (
    "[brindle autopilot] The goal in .brindle/goals.md (now .brindle/goals/{root_id}.md) wasn't set: "
    "{why} Call set_goal with that goal and checks that run here, then start working toward it."
)


class AutopilotError(RuntimeError):
    pass


class RouteUnavailable(AutopilotError):
    """No eligible profile can take this task right now."""


# -- goals.md ---------------------------------------------------------------


@dataclass
class Plan:
    goal: str
    detail: str | None
    milestones: list[tuple]   # title, check, detail, then optional profile, repo, phase, after_push, follows
    refused: str | None = field(default=None, compare=False)   # why set_goal refused it (enable)


PROFILE_RE = re.compile(r"^\s*profile:\s*`?([\w.-]+)`?\s*$", re.I)
PHASE_RE = re.compile(r"^\s*phase:\s*(\S.*?)\s*$", re.I)
AFTER_PUSH_RE = re.compile(r"^\s*after_push:\s*(\S+)\s*$", re.I)
FOLLOWS_RE = re.compile(r"^\s*follows:\s*(\[.*\])\s*$", re.I)
REPO_RE = re.compile(r"^\s*repo:\s*`?([\w.-]+)`?\s*$", re.I)
CHECK_RE = re.compile(r"^\s*check(?:@([\w.-]+))?:\s*`?(.+?)`?\s*$", re.I)
FENCED_CHECK_RE = re.compile(r"^\s*check(?:@([\w.-]+))?:\s*$", re.I)   # the command is the fenced block below
FENCE_RE = re.compile(r"^(`{3,})")


def _fences(lines: list[str]) -> dict[int, tuple[int, int]]:
    """Fenced blocks: opening line index -> (closing line index, index after
    the block). Nothing inside a block is a heading, field or status line."""
    out, i = {}, 0
    while i < len(lines):
        if m := FENCE_RE.match(lines[i]):
            close = re.compile(rf"^`{{{len(m.group(1))},}}\s*$")
            j = next((k for k in range(i + 1, len(lines)) if close.match(lines[k])), len(lines))
            out[i] = (j, min(j + 1, len(lines)))
            i = j + 1
        else:
            i += 1
    return out


def parse_goals(text: str) -> Plan | None:
    """``# Goal`` then ``## Milestone`` sections, each with an optional
    ``check: <command>`` line (``check@<alias>: <command>`` runs it in a repo
    attached to the session; so does a ``repo: <alias>`` line), a
    ``profile: <name>`` line and a ``phase: <name>`` line (the app folds
    consecutive milestones of one phase together). A bare ``check:`` line followed by a fenced
    block takes the block as the command (any number of lines). A detail
    line starting with a backslash is that line without it, so detail can
    hold text that would otherwise read as a heading or a field. Returns None
    when there's no goal heading."""
    goal, detail_lines = None, []
    milestones: list[list] = []
    lines = text.splitlines()
    fences = _fences(lines)
    i = 0
    while i < len(lines):
        line = lines[i]
        detail = milestones[-1][2] if milestones else detail_lines
        if i in fences:   # a code block in the detail: kept verbatim
            detail.extend(lines[i:fences[i][1]])
            i = fences[i][1]
            continue
        i += 1
        if m := re.match(r"^#\s+(.+?)\s*$", line):
            if goal is None:
                goal = m.group(1)
            continue
        if m := re.match(r"^##\s+(.+?)\s*$", line):
            milestones.append([m.group(1), None, [], None, None, None, None, None])
            continue
        if milestones and STATUS_RE.match(line):
            continue   # written by sync_goals_file: information only, never read back
        if milestones and milestones[-1][6] is None and (m := AFTER_PUSH_RE.match(line)):
            milestones[-1][6] = m.group(1)
            continue
        if milestones and milestones[-1][7] is None and (m := FOLLOWS_RE.match(line)):
            try:
                milestones[-1][7] = json.loads(m.group(1))
            except ValueError as e:
                raise AutopilotError("follows needs a JSON list of milestone titles") from e
            continue
        if milestones and milestones[-1][3] is None and (m := PROFILE_RE.match(line)):
            milestones[-1][3] = m.group(1)
            continue
        if milestones and milestones[-1][5] is None and (m := PHASE_RE.match(line)):
            milestones[-1][5] = m.group(1)
            continue
        if milestones and milestones[-1][4] is None and (m := REPO_RE.match(line)):
            milestones[-1][4] = m.group(1)
            continue
        if milestones and milestones[-1][1] is None and i in fences and (m := FENCED_CHECK_RE.match(line)):
            close, after = fences[i]
            milestones[-1][1] = "\n".join(lines[i + 1:close])
            i = after
        elif milestones and milestones[-1][1] is None and (m := CHECK_RE.match(line)):
            milestones[-1][1] = m.group(2)
        else:
            detail.append(line[1:] if line.startswith("\\") else line)
            continue
        if m.group(1):
            milestones[-1][4] = m.group(1)
    if not goal:
        return None
    clean = lambda lines: "\n".join(lines).strip() or None  # noqa: E731
    return Plan(goal, clean(detail_lines), [_item(t, c, clean(d), *fields) for t, c, d, *fields in milestones])


def _item(title: str, check: str | None, detail: str | None,
          profile: str | None, repo: str | None, phase: str | None = None, after_push: str | None = None,
          follows: list[str] | None = None) -> tuple:
    if follows is not None:
        return (title, check or None, detail, profile, repo, phase, after_push, follows)
    if after_push:
        return (title, check or None, detail, profile, repo, phase, after_push)
    item: tuple = (title, check or None, detail)
    if profile or repo or phase:
        item += (profile or None,)
    if repo or phase:
        item += (repo or None,)
    if phase:
        item += (phase,)
    return item


def _escaped(detail: str) -> list[str]:
    """``detail``'s lines, each that ``parse_goals`` would read as something
    other than detail text behind a backslash."""
    def special(line: str) -> bool:
        return (line.startswith(("\\", "#")) or any(r.match(line) for r in (
            FENCE_RE, STATUS_RE, PROFILE_RE, PHASE_RE, REPO_RE, AFTER_PUSH_RE, FOLLOWS_RE, CHECK_RE, FENCED_CHECK_RE)))
    return ["\\" + line if special(line) else line for line in detail.splitlines()]


def _check_lines(check: str, repo: str | None) -> list[str]:
    key = f"check@{repo}:" if repo else "check:"
    m = CHECK_RE.match(f"{key} {check}")
    if m and m.group(2) == check:
        return [f"{key} {check}"]
    # Anything a one-line field can't hold exactly (several lines, edge
    # backticks or spaces) goes in a fenced block longer than any run inside.
    fence = "`" * max(3, 1 + max((len(r) for r in re.findall(r"`+", check)), default=0))
    return [key, fence, *check.split("\n"), fence]


def render_goals(plan: Plan, statuses: list[str]) -> str:
    """``plan`` as goals.md text that ``parse_goals`` reads back as ``plan``,
    with ``statuses`` (one ``status_line`` per milestone)."""
    out = [f"# {plan.goal}", ""]
    if plan.detail:
        out += [*_escaped(plan.detail), ""]
    for item, status in zip(plan.milestones, statuses):
        title, check, detail = item[:3]
        profile = item[3] if len(item) > 3 else None
        repo = item[4] if len(item) > 4 else None
        phase = item[5] if len(item) > 5 else None
        out += [f"## {title}", status]
        if len(item) > 6 and item[6]:
            out.append(f"after_push: {item[6]}")
        if len(item) > 7 and item[7] is not None:
            out.append(f"follows: {json.dumps(item[7], ensure_ascii=False)}")
        if phase:
            out.append(f"phase: {phase}")
        if check:
            out += _check_lines(check, repo)
        elif repo:
            out.append(f"repo: {repo}")
        if profile:
            out.append(f"profile: {profile}")
        if detail:
            out += _escaped(detail)
        out.append("")
    return "\n".join(out)


def goals_path(root: str) -> Path:
    """The hand-written seed, ``.brindle/goals.md``. config_root: in a linked
    worktree the git-ignored .brindle lives in the main checkout."""
    return config_root(root) / CONFIG_DIR / GOALS_FILE


def session_goals_path(db: DB, root_id: str) -> Path | None:
    """Session ``root_id``'s own goal file, ``.brindle/goals/<root_id>.md``:
    derived from the session, so no two sessions ever write the same file."""
    root = db.get_agent(root_id)
    ws = db.get_workspace(root.workspace_id) if root else None
    if ws is None:
        return None
    base = config_root(ws.path)
    if not (base / CONFIG_DIR).is_dir():
        base = Path(ws.repo_root)   # never create a .brindle that would hide the main checkout's
    return base / CONFIG_DIR / GOALS_DIR / f"{root_id}.md"


def _goals_dir(path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    ignore = path.parent / ".gitignore"
    if not ignore.exists():
        ignore.write_text("*\n", encoding="utf-8")   # session files never dirty the checkout


def _replace(path: Path, text: str) -> None:
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    try:
        tmp.write_bytes(text.encode("utf-8"))
        if path.exists():
            os.chmod(tmp, path.stat().st_mode & 0o7777)
        os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)


def _db_plan(db: DB, root_id: str) -> Plan | None:
    ap = db.get_autopilot(root_id)
    if not ap or not ap.goal:
        return None
    return Plan(ap.goal, (ap.detail or "").strip() or None,
                [_stored_item(db, m) for m in db.milestones(root_id)])


def _stored_item(db: DB, m: Milestone) -> tuple:
    return _item(m.title, m.check_cmd, m.detail, m.profile, m.repo, m.phase_name,
                 push_target(db, m), push_follows(db, m))


def write_goals_file(db: DB, root_id: str) -> None:
    """Write the session's goal to its own file. A file that already says this
    goal is left byte for byte (a check only updates its status lines; see
    ``sync_goals_file``). Never raises."""
    try:
        path, plan = session_goals_path(db, root_id), _db_plan(db, root_id)
        if path is None or plan is None:
            return
        try:
            if parse_goals(path.read_bytes().decode("utf-8")) == plan:
                return
        except OSError:
            pass
        text = render_goals(plan, [status_line(m) for m in db.milestones(root_id)])
        if parse_goals(text) != plan:
            # The file can't say this goal exactly (a title over several
            # lines, say): no file rather than one a resume would misread.
            log.warning("brindle: session %s's goal can't be written to its goal file", root_id)
            path.unlink(missing_ok=True)
            return
        _goals_dir(path)
        _replace(path, text)
    except Exception:  # noqa: BLE001
        log.exception("brindle: couldn't write the session's goal file")


def _adopt_legacy(db: DB, root_id: str) -> None:
    """A session from before each session had its own file kept its goal in
    the shared goals.md it was loaded from (``goals_file``). Give it its own
    file, taking the shared one along when it still says this session's goal
    (so no new session imports it), and forget the shared path."""
    ap = db.get_autopilot(root_id)
    if not ap or not ap.goals_file:
        return
    own, legacy = session_goals_path(db, root_id), Path(ap.goals_file)
    try:
        plan = parse_goals(legacy.read_bytes().decode("utf-8"))
        if own is not None and ap.goal and plan is not None and plan.goal == ap.goal:
            _goals_dir(own)
            os.replace(legacy, own)
    except OSError:
        pass   # gone already (adopted by an older owner of the same file), or unreadable
    db.update_autopilot(root_id, goals_file=None)
    write_goals_file(db, root_id)   # the file says exactly the session's goal


def remove_goals_file(db: DB, root_id: str) -> None:
    """The session's goal is handed over or dropped: remove its file."""
    _adopt_legacy(db, root_id)
    path = session_goals_path(db, root_id)
    if path is not None:
        try:
            path.unlink(missing_ok=True)
        except OSError:
            log.exception("brindle: couldn't remove the session's goal file")


def reload_goals_file(db: DB, root_id: str) -> None:
    """A session resumes: take up edits the person made to its goal file.
    Milestones that keep their title and check keep their results. Never raises."""
    try:
        _adopt_legacy(db, root_id)
        path = session_goals_path(db, root_id)
        if path is None or not path.is_file() or not db.get_autopilot(root_id):
            return
        plan = parse_goals(path.read_bytes().decode("utf-8"))
        if plan is None:
            return
        current = _db_plan(db, root_id)
        if plan != current:
            # The edited file supplies the entire list, so omissions are removals.
            titles = {m[0] for m in plan.milestones}
            drop = [m[0] for m in current.milestones if m[0] not in titles] if current else []
            set_goal(db, root_id, plan.goal, plan.milestones, plan.detail, drop=drop)
    except Exception:  # noqa: BLE001
        log.exception("brindle: couldn't reload the session's goal file")


def _claim_seed(db: DB, root_id: str, ws: Workspace) -> Plan | None:
    """Move a hand-written ``.brindle/goals.md`` to this session's own file.
    The move is atomic, so of sessions starting together only one gets it.
    A goals.md an existing session loaded its goal from (before each session
    had its own file) is that session's: it moves there instead."""
    seed, own = goals_path(ws.path), session_goals_path(db, root_id)
    for other in db.legacy_goal_owners():   # newest first: the newest owner takes the file
        ap = db.get_autopilot(other)
        if other != root_id and ap and ap.goals_file and Path(ap.goals_file).resolve() == seed.resolve():
            _adopt_legacy(db, other)
    if own is None or not seed.is_file():
        return None
    try:
        if parse_goals(seed.read_bytes().decode("utf-8")) is None:
            return None
        _goals_dir(own)
        os.replace(seed, own)
    except FileNotFoundError:
        return None   # another session claimed it first
    return parse_goals(own.read_bytes().decode("utf-8"))


def load_goals_file(root: str) -> Plan | None:
    path = goals_path(root)
    if not path.is_file():
        return None
    return parse_goals(path.read_text(encoding="utf-8"))


# A status line is what sync_goals_file writes under each milestone. The
# format is strict so user prose is never mistaken for one.
STATUS_RE = re.compile(r"^status: (passed|failed|not_done|regressed|pending)( at [0-9a-f]{7,40})?( \(\d{4}-\d{2}-\d{2}\))?\s*$")


def status_line(m: Milestone) -> str:
    """``status: passed at abc1234 (2026-09-29)``: only the state, a short sha
    and a date, nothing else about the session."""
    if m.status not in ("passed", "failed"):
        return "status: pending"
    sha = (m.passed_sha if m.status == "passed" else None) or m.checked_sha
    out = f"status: {m.state or m.status}"
    if sha and re.fullmatch(r"[0-9a-f]{7,40}", sha):
        out += f" at {sha[:7]}"
    if m.checked_at:
        out += time.strftime(" (%Y-%m-%d)", time.localtime(m.checked_at))
    return out


def rewrite_goals(text: str, lines_for: list[str]) -> str | None:
    """``text`` with one status line per milestone (``lines_for``, in order),
    the rest byte for byte. None when the file's milestones don't number
    ``len(lines_for)``."""
    lines = text.splitlines(keepends=True)
    fences = _fences([l.rstrip("\r\n") for l in lines])
    inside = {k for start, (_, after) in fences.items() for k in range(start, after)}
    sections: list[list[int]] = []   # line indexes per milestone, heading first
    for i, line in enumerate(lines):
        if i not in inside and re.match(r"^##\s+(.+?)\s*$", line.rstrip("\r\n")):
            sections.append([i])
        elif sections:
            sections[-1].append(i)
    if len(sections) != len(lines_for):
        return None
    out = lines[:sections[0][0]] if sections else lines
    for idx, new in zip(sections, lines_for):
        body = [lines[i] for i in idx]
        eol = "\r\n" if body[0].endswith("\r\n") else "\n"
        placed, anchor, have_profile, have_check = False, 0, False, False
        check_end = None   # the last line of a fenced check's block: the status goes after it
        kept: list[str] = []
        for j, line in enumerate(body):
            bare = line.rstrip("\r\n")
            if idx[j] in inside:
                kept.append(line)
                if idx[j] == check_end:
                    anchor = len(kept)
                continue
            if j and STATUS_RE.match(bare):
                if not placed:
                    kept.append(new + (line[len(bare):] or eol))
                    placed = True
                continue
            kept.append(line)
            if j and not have_profile and PROFILE_RE.match(bare):
                have_profile, anchor = True, len(kept)
            elif j and not have_check and idx[j] + 1 in fences and FENCED_CHECK_RE.match(bare):
                have_check, check_end = True, fences[idx[j] + 1][1] - 1
            elif j and not have_check and CHECK_RE.match(bare):
                have_check, anchor = True, len(kept)
        if not placed:
            anchor = anchor or 1
            if not kept[anchor - 1].endswith("\n"):
                kept[anchor - 1] += eol
            kept.insert(anchor, new + eol)
        out += kept
    return "".join(out)


def sync_goals_file(db: DB, root_id: str) -> None:
    """Write each milestone's status back to the session's own goal file. What
    goes in it is only passed/failed/pending, a short sha and a date; loading
    it never trusts a status line. Does nothing for a session with no file,
    paused,
    or whose milestones no longer match the file (the person edited it: the
    edit is taken up when the session resumes). Never raises: a file we
    can't write must not fail a check."""
    try:
        _adopt_legacy(db, root_id)
        ap = db.get_autopilot(root_id)
        root = db.get_agent(root_id)
        if not ap or not ap.goal or root is None \
                or root.status in ("paused", "done"):
            return
        path = session_goals_path(db, root_id)
        if path is None or not path.is_file():
            return
        text = path.read_bytes().decode("utf-8")
        plan = parse_goals(text)
        ms = db.milestones(root_id)
        if plan is None or plan.goal != ap.goal or [m[0] for m in plan.milestones] != [m.title for m in ms]:
            return   # the person edited the file: it's taken up on resume
        new = rewrite_goals(text, [status_line(m) for m in ms])
        if new is None or new == text:
            return
        _replace(path, new)
    except Exception:  # noqa: BLE001
        log.exception("brindle: couldn't sync milestone status to the session's goal file")


# -- sessions ----------------------------------------------------------------


def root_of(db: DB, agent_id: str) -> str:
    """The session an agent belongs to: its topmost ancestor."""
    seen = set()
    agent = db.get_agent(agent_id)
    while agent and agent.parent_id and agent.parent_id not in seen:
        seen.add(agent.id)
        parent = db.get_agent(agent.parent_id)
        if parent is None:
            break
        agent = parent
    return agent.id if agent else agent_id


def for_agent(db: DB, agent_id: str) -> Autopilot | None:
    """The autopilot of the session ``agent_id`` belongs to, if it has one."""
    return db.get_autopilot(root_of(db, agent_id))


def saving_cycles(forecasts: Iterable[quota.Forecast]) -> set[tuple[str, str, float]]:
    """The account windows holding token saving's gate (``saves_tokens``) open:
    what turning saving off for a session covers, and so whether there is
    anything to turn off."""
    from brindle import provider_health

    now = time.time()
    return {(forecast.provider, window.scope, window.resets_at)
            for forecast in forecasts if forecast.state == "shortfall"
            for window in forecast.windows
            if quota.account_scope(window.scope) and window.reason != "overage_available"
            and provider_health.window_closing(window.used, window.resets_at, now)}


def set_session_token_saving(db: DB, agent_id: str, enabled: bool,
                             forecasts: Iterable[quota.Forecast] = ()) -> bool:
    """Set the session switch using its current forecasts and return its effective state."""
    root = root_of(db, agent_id)
    if enabled:
        db.set_session_token_saving(root)
    elif cycles := saving_cycles(forecasts):
        db.set_session_token_saving(root, cycles)
    return db.session_token_saving(root)


def enable(db: DB, root_id: str, ws: Workspace, *, claim: bool = True) -> Plan | None:
    """Initialize a new session's goal driver. With ``claim``, a hand-written
    ``.brindle/goals.md`` becomes this session's goal (and file), and is returned:
    with ``refused`` set when set_goal refused it, for the kickoff to say."""
    db.add_autopilot(root_id)
    plan = _claim_seed(db, root_id, ws) if claim else None
    if plan:
        try:
            set_goal(db, root_id, plan.goal, plan.milestones, plan.detail)
        except AutopilotError as e:
            plan = _replace_plan(plan, refused=str(e))
    elif claim:
        restore_archived_goal(db, root_id, ws)
    return plan


# -- a deleted session's goal, kept for its branch ----------------------------------


def archive_extras(db: DB, root_id: str) -> dict:
    """What a goal archive keeps beside the rows (``DB._archive_goals``):
    the session's repo and branch, the branch's tip, and its goal file's
    text as the person may have edited it. Read before its rows are deleted.
    Never raises: what can't be read is left out, except that ``unmarked``
    says the branch is there but its lifecycle token couldn't be had, so
    the archive couldn't be told apart from a later branch of its name
    (``DB._goal_archive_extras`` then keeps the session)."""
    from brindle import git

    out: dict = {}
    try:
        root = db.get_agent(root_id)
        ws = db.get_workspace(root.workspace_id) if root else None
        if ws is None:
            return out
        out.update(repo_root=ws.repo_root, branch=ws.branch)
        out["tip"] = git.run(["rev-parse", "--verify", "--quiet", f"refs/heads/{ws.branch}"], ws.repo_root,
                             check=False).stdout.strip() or None
        if out["tip"]:   # never for a branch already gone: a later one of its name would inherit the mark
            out["branch_mark"] = _branch_mark(ws.repo_root, ws.branch, create=True)
        path = session_goals_path(db, root_id)
        if path is not None and path.is_file():
            out["goals_text"] = path.read_bytes().decode("utf-8")
    except Exception:  # noqa: BLE001 - the rows are archived whatever the files say
        log.exception("brindle: couldn't read session %s's branch or goal file for its archive", root_id)
    out["unmarked"] = bool(out.get("tip")) and not out.get("branch_mark")
    return out


# A token in the branch's own git config section, which lives exactly as long
# as the branch: `git branch -d/-m` and brindle's drop_branch remove or move
# it, and no reflog expiry or gc touches it. A branch deleted and made again
# under its name starts without one.
_MARK_KEY = "brindleLifecycle"


def _branch_mark(repo_root: str, branch: str, *, create: bool = False) -> str | None:
    """``branch``'s lifecycle token, made (``create``) when it has none: read,
    made and read back under one lock per repo across brindle's processes, so
    two archives of the branch at once never make two (an existing token is
    never replaced). None when there is none and it couldn't be written (a
    held ``config.lock``, say)."""
    from brindle import git, pipeline

    key = f"branch.{branch}.{_MARK_KEY}"

    def read() -> str | None:
        return git.run(["config", "--get", key], repo_root, check=False).stdout.strip() or None

    repo = hashlib.sha1(os.path.realpath(repo_root).encode()).hexdigest()[:16]
    with pipeline._reentrant_lock("branch-mark-" + repo):
        mark = read()
        if mark is None and create:
            if git.run(["config", key, secrets.token_hex(8)], repo_root, check=False).returncode == 0:
                mark = read()
    return mark


def _archive_fits(ws: Workspace, arc: GoalArchive) -> bool:
    """Whether ``ws`` is the archived session's branch reopened, not a new
    branch that only has its name, whether or not commits were made or
    merged since: its lifecycle token is still the one archived."""
    from brindle import git

    try:
        return arc.branch_mark is not None and _branch_mark(ws.repo_root, ws.branch) == arc.branch_mark
    except git.GitError:
        return False


def restore_archived_goal(db: DB, root_id: str, ws: Workspace) -> bool:
    """A new session on a branch whose earlier session was deleted (closed
    and then swept, killed, dropped) takes that session's goal back: its
    milestones with their checks and results, and its goal file as it was
    (edits in it are taken up as on a resume). True when it did. Never raises."""
    try:
        arc = db.goal_archive_for(ws.repo_root, ws.branch) if ws.branch else None
        if arc is None or not _archive_fits(ws, arc):
            return False
        if not db.restore_goal_archive(arc.root_id, root_id):
            return False   # another session took it back first
    except Exception:  # noqa: BLE001 - a session starts without it rather than not at all
        log.exception("brindle: couldn't restore the goal archived for %s", ws.branch)
        return False
    path = session_goals_path(db, root_id)
    if arc.goals_text and path is not None and parse_goals(arc.goals_text) is not None:
        try:
            _goals_dir(path)
            _replace(path, arc.goals_text)
        except OSError:
            log.exception("brindle: couldn't restore the session's goal file")
        reload_goals_file(db, root_id)
    write_goals_file(db, root_id)
    ap = db.get_autopilot(root_id)
    bus.publish_agent(db, "autopilot.goal", root_id, goal=ap.goal if ap else None,
                      milestones=len(db.milestones(root_id)))
    return True


def set_enabled(db: DB, root_id: str, on: bool) -> None:
    """Deprecated compatibility entry point; pausing stops a session."""
    db.add_autopilot(root_id)
    db.update_autopilot(root_id, enabled=1)


def milestone_items(db: DB, root_id: str, milestones: list[dict]) -> list[tuple]:
    """``set_goal``'s milestones from their JSON form, {"title", "check",
    "detail", "profile", "repo", "phase", "after_push", "follows"}; checks may name a repo as "@<alias>: <command>"."""
    from brindle import repos

    items = []
    for m in milestones:
        title = str(m.get("title", "")).strip()
        if not title:
            raise AutopilotError("Every milestone needs a title.")
        repo_alias, check = repos.split_check(str(m.get("check") or ""))
        repo_alias = str(m.get("repo") or "").strip() or repo_alias
        if repo_alias and repos.resolve_attached(db, root_id, repo_alias) is None:
            raise AutopilotError(f"Milestone {title!r} names repo {repo_alias!r}, which isn't attached "
                                 "to this session (list_repos shows what is).")
        item = (title, check, (str(m.get("detail") or "").strip() or None),
                str(m.get("profile") or "").strip() if "profile" in m else None, repo_alias)
        phase = " ".join(str(m.get("phase") or "").split())
        target = str(m.get("after_push") or "").strip()
        if target or phase:
            item += (phase or None,)
        if target:
            item += (target,)
        if m.get("follows") is not None:
            if not target:
                raise AutopilotError("follows requires after_push")
            item += (m["follows"],)
        items.append(item)
    return items


def _retargeted(db: DB, previous: list[Milestone], milestones: list[tuple]) -> dict[int, Milestone]:
    """The after-push rows of a goal edit that changed their ``after_push``
    target, as {index in ``milestones``: the old row}. A row is its title and
    repo, whatever else now uses its old target. Rows with the same target and
    ``follows`` stay. The rest only edit their ``follows`` when each is still
    on one of their targets and none took another's ``follows`` to a different
    one; else one old and one new row are the one that moved, and more than
    that is refused."""
    old_rows = [(m, target, push_follows(db, m)) for m in previous if (target := push_target(db, m))]
    new_rows = [(i, item, item[7] if len(item) > 7 else None)
                for i, item in enumerate(milestones) if len(item) > 6 and item[6]]
    for row in list(new_rows):
        _, item, follows = row
        kept = next((o for o in old_rows if (o[0].title, o[1], o[0].repo) == (item[0], item[6], item[4])
                     and _same_push_scope(o[2], follows)), None)
        if kept:
            old_rows.remove(kept)
            new_rows.remove(row)
    found: dict[int, Milestone] = {}
    for title, repo in {(m.title, m.repo) for m, _, _ in old_rows}:
        old = [o for o in old_rows if (o[0].title, o[0].repo) == (title, repo)]
        new = [n for n in new_rows if (n[1][0], n[1][4]) == (title, repo)]
        targets = {target for _, target, _ in old}
        if all(item[6] in targets and not any(item[6] != target and _same_push_scope(scope, follows)
                                              for _, target, scope in old)
               for _, item, follows in new):
            continue
        if len(old) > 1 or len(new) > 1:
            raise AutopilotError(f"Not set: which after-push milestone {title!r} moves to which target is ambiguous. "
                                 "Change one after_push target at a time, or give the milestones different titles.")
        found[new[0][0]] = old[0][0]
    return found


def set_goal(db: DB, root_id: str, goal: str,
             milestones: list[tuple], detail: str | None = None, *,
             summary: str | None = None, replace: bool = False,
             drop: list[str] | None = None, carried: bool = False,
             from_agent: bool = False, asked: str | None = None) -> list[str]:
    """Record the goal and its milestones, ``(title, check, detail[, profile[, repo[, phase]]])``.
    Append omitted milestones in their old order unless named in ``drop`` or
    replacing the goal. Return the titles removed from the goal in their old order.
    A milestone that keeps its title and check keeps its last result. A big
    goal may open brindle's offer to plan it first (``consider_plan_offer``).
    Rewording or growing the goal keeps the session's offer, answered or not;
    only ``replace=True`` (an explicit, unrelated new goal) gives it a fresh one.
    A check this platform's shell can't run is refused (spawn.check_refusal);
    ``carried`` milestones move a goal already set (a handover) and aren't
    checked again: a refused one fails when it runs instead.
    Only ``replace`` clears the phases' landing records: rewording the goal
    doesn't announce or land a passed phase again."""
    if not goal.strip():
        raise AutopilotError("the goal needs a title")
    for item in milestones:
        if len(item) > 7 and item[7] is not None and (
            not item[6] or not isinstance(item[7], list) or
            not all(isinstance(t, str) and t.strip() for t in item[7])
        ):
            raise AutopilotError("follows requires after_push and a list of milestone titles")
        if len(item) <= 6 or not item[6]:
            continue
        if not re.fullmatch(r"[1-9]\d*|[\w.][\w.-]*/[^\s:*?\[\\]+", item[6]):
            raise AutopilotError("after_push needs a PR number or remote/branch")
        if not (item[1] or "").strip():
            raise AutopilotError("after_push needs a check command")
        from brindle import github_checks, github_prs, repos

        if (not carried and not item[6].isdecimal() and github_checks.PR_CHECKS_COMMAND.match(item[1])
                and github_prs.needs_rest()):
            if item[4]:
                attached = repos.resolve_attached(db, root_id, item[4])
                cwd = repos.target_workspace(db, root_id, attached.repo_root).path if attached else None
            else:
                root = db.get_agent(root_id)
                ws = db.get_workspace(root.workspace_id) if root else None
                cwd = ws.path if ws else None
            env = github_checks.remote_gh_env(cwd, item[6].split("/", 1)[0]) if cwd else None
            if cwd and env and github_prs.serves(cwd, env["GH_REPO"]):
                raise AutopilotError("brindle's GitHub sign-in needs a PR number for gh pr checks after_push")
    for m in [] if carried else milestones:
        refusal = spawn.check_refusal(m[1]) if m[1] else None
        if refusal:
            raise AutopilotError(f"Not set: milestone {m[0]!r}'s check {refusal}")
    # Before the goal changes: a shared goals.md still saying the old goal
    # would otherwise look unowned and seed the next session with it.
    _adopt_legacy(db, root_id)
    ap = db.get_autopilot(root_id)
    fields: dict[str, object] = {}
    if summary is None and ap is not None and ap.goal == goal.strip():
        summary = ap.summary
    short = " ".join((summary or "").split()) or " ".join(goal.split())
    if len(short) > 30:
        prefix = short[:31]
        short = prefix.rsplit(" ", 1)[0] if " " in prefix else short[:30]
    fields["summary"] = short
    if ap is None or ap.goal != goal.strip():
        fields["audit_history"] = None
        if ap is None or replace:
            fields["plan_offer"] = None     # an unrelated goal gets its own, single offer
            fields["offer_goal_at"] = time.time()
    if ap is None or ap.goal != goal.strip() or not ap.goal_sha:
        root = db.get_agent(root_id)
        ws = db.get_workspace(root.workspace_id) if root else None
        fields["goal_sha"] = _commit(ws, tracked_only=True)
    new_push_targets = []
    # Sweeps must see the old goal and its landing claims, or the complete
    # replacement. Preserved check results belong to the same transaction.
    from brindle import model_choice, sessions
    from brindle.tasks import session_queue_lock

    with session_queue_lock(db, root_id), db.tx() as c:
        previous = db.milestones(root_id)
        changed = []
        if from_agent:
            milestones, changed = model_choice.prepare_milestones(db, root_id, milestones, previous, asked)
        sent = {m[0] for m in milestones}
        omitted = [m for m in previous if m.title not in sent]
        drop_titles = set(drop or ())
        dropped = list(dict.fromkeys(m.title for m in omitted if replace or m.title in drop_titles))
        if not replace:
            milestones = milestones + [_stored_item(db, m) for m in omitted if m.title not in drop_titles]
        if not milestones:
            raise AutopilotError("give at least one milestone")
        retargeted = {} if replace else _retargeted(db, previous, milestones)
        if ap is None or replace:
            c.execute("DELETE FROM phase_landings WHERE root_id=?", (root_id,))
            c.execute("DELETE FROM phase_prs WHERE root_id=?", (root_id,))
        # Changed milestones need a fresh audit.
        db.update_autopilot(root_id, goal=goal.strip(), detail=detail, state="running", note=None,
                            auditor_id=None, audit_sha=None, audit_ok=None, **fields)
        sessions.reclaim_work(c, root_id)
        db.set_milestones(root_id, milestones)
        model_choice.record_milestones(c, root_id, changed, from_agent=from_agent)
        # Row ids change on every edit. Bind their marks in the goal transaction:
        # a gate seeing a new row must already see its after-push designation.
        current = db.milestones(root_id)
        if replace or {(m.title, m.check_cmd) for m in current} - {(m.title, m.check_cmd) for m in previous}:
            c.execute("DELETE FROM agent_marks WHERE agent_id=? AND kind=?", (root_id, GOAL_REACHED_MARK))
        previous_by_key = {}
        previous_by_scope = {}
        group_parts = {}
        for old in previous:
            if target := push_target(db, old):
                key = (old.title, target, old.repo)
                scope = push_follows(db, old)
                previous_by_scope[key, frozenset(scope) if scope is not None else None] = old
                parts, _, _ = _push_snapshot(db.mark(root_id, f"push_snapshot:{old.id}"))
                group_parts.setdefault(key, []).extend(parts)
            else:
                key = (old.title, old.check_cmd)
            previous_by_key[key] = old
        for index, (m, item) in enumerate(zip(current, milestones)):
            target = item[6] if len(item) > 6 else None
            follows = item[7] if len(item) > 7 else None
            key = (m.title, target, m.repo) if target else (m.title, m.check_cmd)
            prev = previous_by_key.get(key)
            if old := retargeted.get(index):
                prev, key = old, (old.title, push_target(db, old), old.repo)
            if target:
                prev = previous_by_scope.get((key, frozenset(follows) if follows is not None else None), prev)
                if follows is not None:
                    c.execute("INSERT INTO agent_marks(agent_id, kind, value) VALUES(?,?,?)",
                              (root_id, f"push_follows:{m.id}", json.dumps(follows)))
                c.execute("INSERT INTO agent_marks(agent_id, kind, value) VALUES(?,?,?)",
                          (root_id, f"after_push:{m.id}", target))
                evidence = group_parts.get(key, [])
                kept = _ordered_push_parts(part for part in evidence if follows is None or part[2] is None
                                           or part[2] == m.title or part[2] in follows)
                parts, _, goal_baseline = _push_snapshot(db.mark(root_id, f"push_snapshot:{prev.id}") if prev else None)
                if index in retargeted:
                    goal_baseline = None   # the old target's head says nothing about the new one
                    kept = [[*part[:3], None, *part[4:]] for part in kept]
                if kept or goal_baseline is not None:
                    c.execute("INSERT INTO agent_marks(agent_id, kind, value) VALUES(?,?,?)",
                              (root_id, f"push_snapshot:{m.id}", _encode_push_snapshot(kept, goal_baseline)))
                elif not prev or index in retargeted:
                    new_push_targets.append((m, target))
                if index in retargeted:
                    # Its history comes along; the old target's verdict doesn't.
                    c.execute("UPDATE milestones SET passed_sha=?, ever_passed=? WHERE id=?",
                              (prev.passed_sha, prev.ever_passed, m.id))
                    continue
                if [part[:4] for part in kept] != [part[:4] for part in parts]:
                    continue
                if not prev or not _same_push_scope(follows, push_follows(db, prev)):
                    continue  # Recheck the edited scope before restoring a verdict.
            if prev and m.check_cmd != prev.check_cmd:
                continue  # The merge evidence still applies, but the verdict belongs to the old command.
            if target and prev:
                c.execute("INSERT INTO agent_marks(agent_id, kind, value) SELECT agent_id, ?, value "
                          "FROM agent_marks WHERE agent_id=? AND kind=?",
                          (f"push_failure:{m.id}", root_id, f"push_failure:{prev.id}"))
            if prev and prev.status != "pending":
                db.record_check(m.id, prev.status == "passed", prev.output or "", prev.checked_sha,
                                passed_sha=prev.passed_sha, state=prev.state, state_why=prev.state_why,
                                ever_passed=prev.ever_passed)
            elif target and prev:
                c.execute("UPDATE milestones SET output=?, state_why=?, passed_sha=?, ever_passed=? WHERE id=?",
                          (prev.output, prev.state_why, prev.passed_sha, prev.ever_passed, m.id))
        for m in previous:
            c.execute("DELETE FROM agent_marks WHERE agent_id=? AND kind IN (?,?,?,?)",
                      (root_id, f"after_push:{m.id}", f"push_snapshot:{m.id}",
                       f"push_failure:{m.id}", f"push_follows:{m.id}"))
        db.bump_progress(root_id)
    from brindle import milestone_gate

    for m, target in new_push_targets:
        baseline = milestone_gate.push_baseline(db, m, target)
        if baseline is not None:
            with db.tx() as c:
                if push_target(db, m) == target:
                    c.execute("INSERT OR IGNORE INTO agent_marks(agent_id, kind, value) VALUES(?,?,?)",
                              (root_id, f"push_snapshot:{m.id}", json.dumps([[], baseline])))
    publish_goal(db, root_id, goal.strip(), [m[0] for m in milestones])
    if "plan_offer" in fields and ap is not None and ap.plan_offer:
        from brindle import plans, tasks

        if plans.holding(db, root_id) is None:   # the old goal's offer held tasks; the new goal's doesn't
            tasks.on_resumed(db, root_id, why="the new goal")
    return dropped


def publish_goal(db: DB, root_id: str, goal: str, titles: list[str]) -> None:
    """Publish a committed goal and write its session file."""
    from brindle import visuals

    visuals.claim_approvals(db, root_id, goal)
    bus.publish_agent(db, "autopilot.goal", root_id, goal=goal, milestones=len(titles))
    write_goals_file(db, root_id)
    from brindle import sessions

    # Always, not only when the summary changed: another set_goal may have titled
    # the window since. The refresh reads the committed row.
    sessions.refresh_window_title(db, root_id)
    knowledge.note(db, root_id, knowledge.INTENT, {"summary": "\n".join([goal, *titles]), "paths": []})
    consider_plan_offer(db, root_id)


def _repo_identities(db: DB, root_id: str, milestones: list[Milestone]) -> set[str]:
    """The distinct repositories the milestones run in: an omitted ref is the
    root checkout; an alias or a path resolves to its attached repo's root."""
    from brindle import repos

    root = db.get_agent(root_id)
    ws = db.get_workspace(root.workspace_id) if root else None
    own = os.path.realpath(ws.repo_root) if ws else ""
    found = set()
    for ref in {m.repo or "" for m in milestones}:
        att = repos.resolve_attached(db, root_id, ref) if ref else None
        found.add(os.path.realpath(att.repo_root) if att else own if not ref else ref)
    return found


def plan_offer_scope(db: DB, root_id: str, ap: Autopilot) -> tuple[list[Milestone], int, int, str]:
    """Current work used both to qualify the offer to plan first and explain it in the Inbox."""
    milestones = db.milestones(root_id)
    workers = db.conn.execute("SELECT COUNT(*) FROM agents WHERE parent_id=? AND created_at>=? "
                              "AND mode IN ('assign','handoff','handoff_detached')",
                              (root_id, ap.offer_goal_at or 0)).fetchone()[0]
    text = "\n".join([ap.goal or "", ap.detail or "", *(m.title for m in milestones)])
    return milestones, len(_repo_identities(db, root_id, milestones)), workers, text


def consider_plan_offer(db: DB, root_id: str) -> None:
    """Open the one offer to plan this goal first if it now deserves it: large,
    by milestones or repos (an omitted repo is the root checkout), or
    design-heavy (brindle.pro.analysis_brief.offer_reasons). Never re-offers a
    goal already offered or answered, never for a goal whose design the person
    approved in Visuals (``visuals.has_approved_design``), and never while a plan is already open
    or plans can't be answered (visuals off or no app connected). While the
    offer is open the session's tasks queue behind it (brindle.plans.holding); the person
    answers it from the Inbox (brindle.plans.answer_offer). Run when the goal
    changes, and only before any worker is assigned for it; never raises."""
    try:
        from brindle import plans, visuals
        from brindle.daemon import holds
        from brindle.pro import analysis_brief

        ap = db.get_autopilot(root_id)
        if ap is None or not ap.goal or ap.plan_offer is not None or not visuals.enabled() \
                or not holds.app_connected() or plans.open_plan(db, root_id) is not None \
                or visuals.has_approved_design(db, root_id, ap.goal):
            return
        milestones, repos, workers, text = plan_offer_scope(db, root_id, ap)
        queued = db.conn.execute(
            "SELECT 1 FROM tasks WHERE state != 'cancelled' AND created_at >= ? AND (caller_id = ? "
            "OR caller_id IN (SELECT id FROM agents WHERE parent_id = ?)) LIMIT 1",
            (ap.offer_goal_at or 0, root_id, root_id)).fetchone()
        if workers or queued:   # work already assigned, started or queued: an offer now would hold it
            return
        if analysis_brief.deserves_offer(len(milestones), repos, text, workers) \
                and db.open_plan_offer(root_id, ap.goal, plans.OFFER_OPEN + secrets.token_hex(4)):
            bus.publish_agent(db, "autopilot.goal", root_id)
            visuals.settle_offer_for_approval(db, root_id)   # an approval delivered while this was evaluated
    except Exception:  # noqa: BLE001 - an offer is never a reason to fail a goal or a spawn
        log.info("plan offer not evaluated", exc_info=True)


CLI_FOR_PROVIDER = {"claude": "claude", "codex": "codex", "antigravity": "agy", "opencode": "opencode"}


class _QuotaWait(str):
    """A candidate refusal that can lift when its quota or cooldown resets."""


def _unavailable(name: str, cfg: RepoConfig, repo_root: str, gate=None,
                 weight: str | None = None, *, workspace: Workspace | None = None,
                 resolved: tuple[str, str | None] | None = None, user_library: bool = False,
                 profile=None, agent=None, caller: str | None = None, role: str | None = None) -> str | None:
    """Why routing skips profile ``name`` (its provider is in
    ``exclude_providers``, its CLI isn't installed or
    signed in, its provider has a quota or health block, it would break a budget
    (``gate``: a ``brindle.budget.Gate``), it doesn't exist), or None if it's usable."""
    from brindle import quota

    library = None if user_library else repo_root
    try:
        p = profile or load_profile(name, library)
    except KeyError:
        source = cfg.routing_sources.get(weight or "", "DEFAULT_ROUTING")
        return f"no profile {name} in {source}, skipped {name}"
    if p.provider in cfg.exclude_providers:
        return f"{p.provider} is excluded from routing, skipped {name}"
    over = gate.why_not(name, weight) if gate is not None and gate.active else None
    if over:
        return f"over budget, skipped {name} ({over})"
    from brindle import agents
    # Read-only preview: no adopted workspace, branch, setup or model turn.
    ws = workspace or Workspace("preflight", repo_root, "preflight", "root", "", None,
                                repo_root, None, "", 0.0)
    try:
        account = {"skip_unrunnable": True} if cfg.skip_unrunnable and p.provider in ("codex", "antigravity") else {}
        if user_library:
            account["user_library"] = True
        composed = {"profile": profile, "agent": agent} if profile is not None else {}
        problem = agents.model_problem(name, ws, **account, **composed, **({"resolved": resolved} if resolved else {}))
    except agents.AgentError as e:
        problem = str(e)
    if problem:
        return f"{problem}, skipped {name}"
    from brindle import provider_health

    cli = CLI_FOR_PROVIDER.get(p.provider)
    # Use the same provider availability check as reviewer routing.
    model = resolved[1] if resolved else effective_profile_model(p, library) or None
    same = agent if agent is not None and agent.provider == p.provider else None
    home = same.config_home if same else None
    health = provider_health.check(p.provider, model=model,
                                   profile=name, repo_root=repo_root, env=p.env, auth=p.auth, installed=bool(cli),
                                   config_home=home,
                                   credential=lambda: agents.launch_credential(name, p.provider, ws, agent=same,
                                                                              parent_id=caller, role=role))
    if health.state == provider_health.SIGNED_OUT:
        return f"{cli} isn't signed in, skipped {name}"
    if health.state == provider_health.NOT_INSTALLED:
        return f"{cli} isn't installed, skipped {name}"
    if not health.ok:
        from brindle import limit_report

        reason = f"{limit_report.wait_reason(health)}, skipped {name}"
        if health.state in (provider_health.CLOSING, provider_health.LIMITED, provider_health.RATE_LIMITED):
            return _QuotaWait(reason)
        return reason
    if p.provider == "native" and quota.native_down(repo_root, _replace_plan(p, model=model) if model else p):
        return f"local model server not answering, skipped {name}"
    return None


def tier_order(cfg: RepoConfig, weight: str) -> list[str]:
    """``weight``'s candidates in the order routing tries them: the built-in
    tier ranking for the default lists, the configured order otherwise."""
    from brindle.worker_models import TIER_PREFERENCES

    order = list(cfg.routing.get(weight, []))
    if cfg.routing_sources.get(weight) == "DEFAULT_ROUTING" and not cfg.routing_locked.get(weight):
        preferred = TIER_PREFERENCES.get(weight, ())
        # Follow the built-in tier ranking; explicit routing keeps its configured order.
        order = sorted(order, key=lambda name: preferred.index(name) if name in preferred else len(preferred))
    return order


def eligible(cfg: RepoConfig, repo_root: str, weight: str, gate=None, *, ceiling: str | None = None,
             design_heavy: bool = False, standing_fable: bool = False) -> tuple[list[str], list[str], list[str], dict[str, str]]:
    """(order, remaining, skipped, over) for a ``weight`` task: the tier's
    candidates in routing's order under the ceiling (``ceiling``, else the
    repo's ``max_weight``), those it can run now, why each other was
    skipped, and which a budget (``gate``) ruled out. Read-only: routing and
    the goal preview both judge candidates by it."""
    from brindle.profiles import existing_profiles

    skipped: list[str] = []
    remaining: list[str] = []
    over: dict[str, str] = {}
    weight_order = {"light": 0, "medium": 1, "heavy": 2, "advanced": 3, "reasoning": 3, "complex": 3}
    effective_ceiling = ceiling or (cfg.max_weight if (cfg.max_weight and cfg.max_weight in weight_order) else None)
    order = existing_profiles(tier_order(cfg, weight), repo_root)
    if effective_ceiling:
        order = [n for n in order if weight_order[profile_weight(n, cfg, repo_root)] <= weight_order[effective_ceiling]]
    for name in order:
        if not cfg.routing_allows(name, design_heavy, standing_fable=standing_fable):
            skipped.append(f"Fable is reserved for design-heavy tasks, skipped {name}")
            continue
        why = _unavailable(name, cfg, repo_root, gate, weight)
        if why:
            skipped.append(why)
            if why.startswith("over budget"):
                over[name] = why
        else:
            remaining.append(name)
    return order, remaining, skipped, over


def _saving_forecast(name: str, repo_root: str, resolved: tuple[str, str | None] | None,
                     now: float, *, user_library: bool = False,
                     shown: dict[str, quota.Quota] | None = None,
                     project: Callable[[quota.Quota, str | None], quota.Forecast] | None = None) -> quota.Forecast | None:
    """The forecast ``name``'s new work is judged on. ``shown``: each provider's
    reading already forecast; the same one is forecast again only for a cap on
    this profile's model, and another one (its own subscription) always."""
    from brindle import policy, provider_health

    profile = load_profile(name, None if user_library else repo_root)
    provider = resolved[0] if resolved else profile.provider
    if provider not in quota.PROVIDERS or provider == "native":
        return None
    reading = quota.get(provider, repo_root=repo_root, env=profile.env, auth=profile.auth, now=now)
    if reading is None:
        return None
    seen = shown is not None and reading == shown.get(provider)
    if seen and not any(w.name for w in reading.windows):
        return None
    model = resolved[1] if resolved else policy._profile_fields(
        name, repo_root, resolve_version=True, user_library=user_library)[1]
    if shown is not None and not any(provider_health._window_applies(w, model) for w in reading.windows):
        if seen:
            return None
        model = None    # the account's own windows: one forecast, however many profiles read it
    return project(reading, model) if project else quota.forecast(reading, model=model, now=now)


def saves_tokens(low: quota.Forecast | None, repo_root: str, now: float, *,
                 env: dict[str, str] | None = None, auth: str | None = None) -> bool:
    """Token saving's gate, for dispatch and what the app says of it: ``low`` is
    forecast to run short, and its account (``env``, ``auth``) has an account-wide
    window measured at provider_health.CLOSING_PERCENT. A forecast alone moves nothing."""
    from brindle import provider_health

    return (low is not None and low.state == "shortfall"
            and provider_health.closing(low.provider, now=now, repo_root=repo_root, env=env, auth=auth) is not None)


def _on_claude(name: str, repo_root: str | None,
               model_fields: Callable[[str], tuple[str, str | None] | None] | None = None) -> bool:
    """Whether ``name`` runs on Claude, as its launch would resolve it."""
    from brindle import cascade

    provider = cascade._provider(name, repo_root)
    if provider and model_fields and (resolved := model_fields(name)):
        provider = resolved[0]
    return provider == "claude"


def tier_locked(cfg: RepoConfig, weight: str, agent: str | None = None) -> bool:
    """Whether a ``weight`` task may run only on the owner's own list. A lock from
    before rules holds until a saved rule replaces the one it was converted to
    (``migrated_lists``). ``agent``'s own pins are as strict only in legacy mode;
    they and a reviewer's own size lists are the owner's choice too, and come before the locked list, as
    they did before rules."""
    if cfg.routing_rules is False:
        return bool(cfg.routing_locked.get(weight) or (agent and cfg.agent_models.get(agent, {}).get(weight)))
    _, converted = cfg.migrated_lists.get(weight, ([], None))    # an empty list converts to no rule
    return bool(cfg.routing_locked.get(weight)) and cfg.routing_rules.get(weight) is converted


def manual_saving(db: DB, repo_root: str | None,
                  model_fields: Callable[[str], tuple[str, str | None] | None] | None = None,
                  ) -> Callable[[str], bool] | None:
    """Which candidates manual token saving (``DB.manual_token_saving``) defers
    (``cascade.Result.saving``): those on Claude. None while it is off."""
    if not db.manual_token_saving():
        return None
    return lambda name: _on_claude(name, repo_root, model_fields)


@reading_for_routing(join=True)     # every candidate is judged from the same profiles and environment
def _route_by_weight(db: DB, cfg: RepoConfig, repo_root: str, weight: str, task: str | None,
                     files: list[str] | None,
                     decision: dict | None = None, gate=None,
                     ceiling: str | None = None, design_heavy: bool = False,
                     goal: dict | None = None, after: list[str] | None = None,
                     policy: dict | None = None, agent: str | None = None,
                     pin: str | None = None,
                     saving: bool = False, saving_from: str | None = None,
                     preview: bool = False, user_library: bool = False) -> tuple[str | None, bool, str]:
    """(profile, learned, why) for a task of ``weight``; profile is None when
    every candidate for the tier is out. ``decision`` gets the ``baseline``
    (the pick without learning). It gets ``over_budget`` and ``quota_waits``
    when the cascade is exhausted, or ``demoted_from`` when a budget moved
    the task to a cheaper candidate. Candidates come from the
    cascade (brindle.cascade): the tier, then the rest of the pool when the
    tier has nothing runnable, ordered by the measured table. ``after``:
    profiles this task already ran on (their providers are left out).
    ``policy``: the assignment's context for the repo's policy (``mode``,
    ``branch``, ``actor``), asked of each candidate as a fresh assign would;
    the delegation's own policy guard still decides the final pick.
    ``agent``: who does the task (an agent profile, joined to the pick at
    launch); its runnable ``agent_models`` pins take priority over a size
    preference. The learner weighs the remaining automatic choices.

    Manual token saving (``manual_saving``) leaves Claude out of the automatic
    choices while another candidate can run; a lock, pin or rule that puts
    Claude first stands. ``saving_from``: an unsized task's pick, which this one
    replaces only when ``decision["token_saving"]`` says it saves."""
    from brindle import cascade, learning, model_choice, policy as pol, routing_goal

    own_order = (cfg.agent_models.get(agent, {}).get(weight) or None) if agent else None
    locked = tier_locked(cfg, weight, agent)
    if goal is None and not locked:
        goal = routing_goal.for_learner(repo_root)
    ctx = dict(policy or {})
    model_fields = ctx.get("model_fields")
    workspace = ctx.get("workspace")
    library = None if user_library else repo_root
    defer = None if locked else manual_saving(db, library, model_fields)
    try:
        running = pol.running_workers(db, repo_root)
    except Exception:  # noqa: BLE001 - the policy decides what an unknown count means
        running = None

    def refusal(name: str) -> str | None:
        resolved = model_fields(name) if model_fields else None
        d = pol.assign_decision(cfg, repo_root, name, task or "", ctx.get("mode", "assign"), files=files,
                                weight=weight, branch=ctx.get("branch"), actor=ctx.get("actor"),
                                **({"user_library": True} if user_library else {}),
                                **({"managed": ctx["managed"]} if preview and "managed" in ctx else {}),
                                running_workers=running, **({"resolved": resolved} if resolved else {}))
        # A denial is a denial whatever its text: an empty reason never reads as allowed.
        return None if d.allowed else (d.reason or "the repo's policy refused it")

    def availability(name: str) -> str | None:
        return _unavailable(name, cfg, repo_root, gate, weight, workspace=workspace,
                            resolved=model_fields(name) if model_fields else None,
                            caller=getattr(ctx.get("actor"), "id", None), role=agent,
                            **({"user_library": True} if user_library else {}))

    try:
        # With a learner, every replacement is checked so it can weigh them all.
        learner = cfg.routing_rules is False and not locked and learning.plugin(cfg, repo_root) is not None
    except Exception:  # noqa: BLE001 - no learner: the table's order stands
        learner = False
    found = cascade.workers(cfg, library, weight, gate=gate, ceiling=ceiling, design_heavy=design_heavy,
                            standing_fable=model_choice.standing_fable(
                                db, repo_root, weight, getattr(ctx.get("actor"), "id", None)),
                            **({"provider": pin} if pin else {}),
                            after=after or (), weights=goal, policy=refusal, full=learner or defer is not None, agent=agent,
                            **({"availability": ctx.get("availability") or availability}
                               if workspace or preview or ctx.get("actor") else {}))
    if preview and decision is not None:
        decision["cascade"] = found
    order, remaining = found.pool, found.order
    own = set(own_order if own_order is not None else tier_order(cfg, weight))
    over = {n: why for n, why in found.skipped if why.startswith("over budget")}
    # When the tier is out, include fallback reasons even if the entire pool is blocked.
    in_tier = any(n in own for n in remaining)
    skipped = [why for n, why in found.skipped if n in own or not in_tier]
    if over and decision is not None:
        if not remaining:
            decision["over_budget"] = list(over.values())
        else:
            first = next(iter(over))
            if order.index(first) < order.index(remaining[0]):
                decision["demoted_from"] = first
    if not remaining:
        if decision is not None:
            decision["quota_waits"] = [why for why in skipped if isinstance(why, _QuotaWait)]
        if found.policy_refused and decision is not None and not preview:
            # Audit the policy denial for the candidate that could otherwise have run.
            name = found.policy_refused[0]
            resolved = model_fields(name) if model_fields else None
            d = pol.check_assign(cfg, repo_root, name, task or "", ctx.get("mode", "assign"), files=files,
                                 weight=weight, branch=ctx.get("branch"), actor=ctx.get("actor"),
                                 running_workers=running, **({"resolved": resolved} if resolved else {}))
            decision["policy_refusal"] = (d.reason or "the repo's policy refused it") if not d.allowed \
                else dict(found.skipped)[name]
        constraint = f" on pinned provider {pin}" if pin else ""
        return None, False, f"every {weight} candidate{constraint} was out ({'; '.join(skipped) or 'none configured'})"
    if not in_tier:
        skipped.insert(0, f"every {weight} candidate was out, so the cascade went on")
    remaining = found.saving(defer)
    moved = defer is not None and defer(saving_from or found.first) and not defer(remaining[0])
    if moved and decision is not None:
        decision["token_saving"] = True
    if preview:     # its fallback is read from the order, so what saving deferred goes last
        found.order = [*remaining, *(n for n in found.order if n not in remaining)]
    if locked or found.preferred:
        pick, reason = None, None   # the owner pinned this tier (or the agent's own order): learning never overrides it
    else:
        # The cascade's order (the measured table, on the goal's weights) is
        # the pick without hosted learning, and the default the learner must
        # beat among every candidate that can run.
        options: dict = {"design_heavy": True} if design_heavy else {}
        if goal is not None:
            options["goal"] = goal
        if agent is not None:
            options["agent"] = agent
        if actor_id := getattr(ctx.get("actor"), "id", None):
            options["agent_id"] = actor_id
        pick, reason = learning.choose_why(db, cfg, repo_root, task, files, candidates=remaining,
                                           weight=weight, default=remaining[0], **options)
    name = pick or remaining[0]
    if decision is not None:
        decision["baseline"] = remaining[0]
        if preview:
            decision["learned_pick"] = pick

    if saving and not locked and not found.preferred:
        now = time.time()

        def forecast(candidate):
            return _saving_forecast(candidate, repo_root, model_fields(candidate) if model_fields else None, now,
                                    **({"user_library": True} if user_library else {}))

        normal = name if moved else saving_from or name
        low = forecast(normal)
        account = load_profile(normal, None if user_library else repo_root) if low else None
        if account and saves_tokens(low, repo_root, now, env=account.env, auth=account.auth):
            from brindle import budget, pricing

            candidates = [normal, *(candidate for candidate in remaining if candidate != normal)]
            forecasts = {candidate: found for candidate in candidates[1:] if (found := forecast(candidate))}
            forecasts[normal] = low
            extra = pricing.repo_overrides(repo_root)
            costs = {candidate: budget.typical(price) for candidate, projection in forecasts.items()
                     if (price := pricing.price_for(projection.model, extra)) is not None}
            alternative = quota.forecast_order(candidates, forecasts, costs)[0]
            if alternative != normal:
                if decision is not None:
                    decision["token_saving"] = True
                if preview:
                    return alternative, False, ""
                info_str = model_cost_info(alternative, cfg, repo_root,
                                           resolved=model_fields(alternative) if model_fields else None)
                return alternative, False, f"{weight.title()} job → {info_str}, picked to save subscription tokens"

    if preview:
        return name, bool(pick), ""

    info_str = model_cost_info(name, cfg, repo_root, resolved=model_fields(name) if model_fields else None)

    why = f"{weight.title()} job → {info_str}"
    picked = f"learning picked it: {reason}" if reason else "learning picked it"
    kept = learning.kept_note(cfg, repo_root)
    detail = [picked if pick else (f"learning kept it: {kept}" if kept else ""),
              "manual token saving is on" if moved else "", *skipped]
    detail = [d for d in detail if d]
    if detail:
        why += f", picked because {', '.join(detail)}"
    return name, bool(pick), why


def effective_profile_model(p, repo_root: str | None = None, default: str | None = None, *,
                            env: dict[str, str] | None = None) -> str:
    """Resolve the model from the profile, an explicit launch default, or the
    environment, with managed route settings taking precedence. ``env``: the
    environment the agent will have, read instead of this process's own."""
    from brindle import profiles

    prof = p
    if isinstance(p, str):
        try:
            prof = profiles.load_profile(p, repo_root)
        except Exception:
            prof = p

    m = getattr(prof, "model", None) or default or ""
    provider = getattr(prof, "provider", None) or "claude"

    # Provider-specific model environment variables in order of provider precedence
    provider_keys = {
        "claude": ("ANTHROPIC_MODEL", "CLAUDE_MODEL", "MODEL"),
        "codex": ("CODEX_MODEL", "OPENAI_MODEL", "MODEL"),
        "antigravity": ("GEMINI_MODEL", "MODEL"),
    }.get(provider, ("MODEL",))

    if not m and getattr(prof, "env", None):
        for k in provider_keys:
            if prof.env.get(k):
                m = prof.env[k]
                break
        if not m:
            for k, v in prof.env.items():
                if "MODEL" in k and v:
                    m = v
                    break
    if not m:
        for k in provider_keys:
            val = (os.environ if env is None else env).get(k)
            if val and val.strip():
                m = val.strip()
                break

    try:
        from brindle.pro import managed_models
        from brindle.agents import managed
        mg = managed(repo_root)
        if mg and not isinstance(prof, str):
            applied = managed_models.apply_profile(mg, prof)
            if applied and applied.model:
                m = applied.model
    except Exception:
        pass
    return m.strip()



def model_cost_info(name: str, cfg: RepoConfig | None = None, repo_root: str | None = None, *,
                    resolved: tuple[str, str | None] | None = None) -> str:
    """Format the worker's display name, effort, id and cost tier."""
    try:
        from brindle import agents, model_catalog, policy, pricing
        from brindle.model_names import describe
        from brindle.profiles import load_profile
        p = load_profile(name, repo_root)
        if resolved:
            _, model = resolved
        elif repo_root and not p.model and model_catalog.default_model(p.provider):
            _, model = policy._profile_fields(name, repo_root)
        else:
            model = agents.routing_model(p, repo_root) if repo_root else p.model
        eff = model if resolved or model != p.model else effective_profile_model(p, repo_root)
        named = describe(p, eff)
        worker = named["display"]
        if named["effort"]:
            worker += f" ({named['effort']})"
        if model and model != p.model:
            worker += f" [{model}]"
        price = (pricing.FREE if pricing.is_local(p.base_url) else
                 pricing.price_for(eff, pricing.repo_overrides(repo_root)))
        tier = model_catalog.cost_tier(price)
        label = {"high": "most expensive tier", "low": "lowest cost tier"}.get(tier, "medium cost tier")
        return f"{worker} · {p.name} · {label}"
    except Exception:
        return name


def cost_tier(name: str, cfg: RepoConfig | None = None, repo_root: str | None = None) -> str:
    """Relative token cost; an unpriced model is explicitly unknown."""
    from brindle import model_catalog, pricing

    try:
        profile = load_profile(name, repo_root)
    except (KeyError, ValueError):
        return "unknown"
    price = (pricing.FREE if pricing.is_local(profile.base_url) else
             pricing.price_for(effective_profile_model(profile, repo_root), pricing.repo_overrides(repo_root)))
    return model_catalog.cost_tier(price)


def profile_weight(name: str, cfg: RepoConfig | None = None, repo_root: str | None = None) -> str:
    """The tier/weight of a profile ('light', 'medium', 'heavy', 'advanced')."""
    if "-fable" in name or "-advanced" in name or "-reasoning" in name:
        return "advanced"
    try:
        p = load_profile(name, repo_root)
        m = effective_profile_model(p, repo_root).lower()
        if any(h in m for h in ("fable", "opus", "o3", "deepseek-r1", "astra")):
            return "heavy"
        if "sonnet" in m:
            return "medium"
        if getattr(p, "effort", None) in ("high", "xhigh", "max"):
            return "heavy"
        if "-heavy" in name:
            return "heavy"
        if getattr(p, "effort", None) in ("low",):
            return "light"
        if any(l in m for l in ("haiku", "flash", "mini", "4o-mini", "luna")):
            return "light"
        if "-light" in name:
            return "light"
    except Exception:
        pass
    if "-heavy" in name:
        return "heavy"
    if "-light" in name:
        return "light"
    if cfg is not None and hasattr(cfg, "routing") and cfg.routing:
        in_light = name in cfg.routing.get("light", [])
        in_med = name in cfg.routing.get("medium", [])
        in_heavy = name in cfg.routing.get("heavy", [])
        in_advanced = name in cfg.routing.get("advanced", []) or name in cfg.routing.get("reasoning", [])
        if in_advanced and not in_heavy and not in_med and not in_light:
            return "advanced"
        if in_heavy and not in_med and not in_light:
            return "heavy"
        if in_light and not in_med and not in_heavy:
            return "light"
        if in_med:
            return "medium"
    return "medium"


def _goal_weights(db: DB, caller_id: str, repo_root: str, goal) -> dict | None:
    """The routing goal's weights for a delegation by ``caller_id`` when its
    task or session sets one (they need the session to resolve), else None:
    the learner then resolves the person's and the repo's itself, and only
    when it is asked. Raises GoalError for a malformed task ``goal``."""
    from brindle import routing_goal

    if goal is not None:
        routing_goal.normalize(goal)
    root = root_of(db, caller_id) if caller_id else None
    if goal is None and not (root and db.session_routing_goal(root)):
        return None
    return routing_goal.for_learner(repo_root, db=db, root_id=root, task=goal)


def _policy_context(db: DB, caller_id: str, given: dict | None) -> dict:
    """What routing tells the repo's policy about the delegation it weighs:
    its mode, branch, caller, and model resolution in an existing workspace."""
    ctx = dict(given or {})
    if "actor" not in ctx:
        ctx["actor"] = db.get_agent(caller_id) if caller_id else None
    if ws := ctx.get("workspace"):
        from brindle.policy import workspace_models

        ctx["model_fields"] = workspace_models(ws, mode=ctx.get("mode", "assign"), parent_id=caller_id or None)
    return ctx


@reading_for_routing(join=True)
def choose_profile(db: DB, caller_id: str, repo_root: str, requested: str | None = None,
                   task: str | None = None, files: list[str] | None = None,
                   weight: str | None = None, why: list[str] | None = None,
                   decision: dict | None = None, *, design_heavy: bool = False,
                   max_tier: str | None = None, goal=None, policy: dict | None = None,
                   agent: str | None = None, require_available: bool = False) -> tuple[str, bool]:
    """The worker profile for a delegation, and whether learning chose it:
    ``requested`` if given, else (when no ``weight`` is given) the first
    unverified milestone's profile in the caller's session, else the repo's
    routing for ``weight`` (the cascade's runnable candidates only, the
    hosted learner choosing among them; AutopilotError when none can run),
    else (no weight) the hosted
    learner's pick among ``learning_candidates``, else the repo's
    ``default_agent``. Raises AutopilotError if it doesn't exist. An
    explanation of a routed pick is appended to ``why``. ``decision`` is
    filled with what ``brindle.savings`` records: the ``profile``, the
    ``baseline`` (the pick without learning), ``learned`` and the ``weight``.
    ``design_heavy`` allows Fable when ``fable_for_design_only`` is enabled;
    it does not change the task's weight. ``max_tier``: a ceiling for this
    delegation alone (a fast-path task's "medium"), applied like the repo's
    ``max_weight`` to routing, its fallbacks and the final pick; the tighter wins.
    ``goal``: this task's own routing goal (a preset name or weights), over
    the session's, the repo's and the person's (brindle.routing_goal); the
    learner is asked with the one in force. ``policy``: the delegation's
    ``mode`` and ``branch``, so routing asks the repo's policy about each
    candidate as the assignment will (default mode "assign").

    Who does a ``weight`` task: ``requested`` when it names an agent (a
    profile with no model of its own, see ``routed_agent``), else ``agent``,
    else the milestone's profile when it is an agent, else the repo's
    ``default_agent`` when it is an agent. The task is then routed
    by size like any other (the agent's own ``agent_models`` order first) and
    ``decision["agent"]`` names who, for the launch to join to the pick.
    Naming a model or a pinned profile runs that profile, as before.
    With no ``weight``, manual token saving moves an agent (named, a
    milestone's or the default) to another model the same way."""
    from brindle import cascade, model_choice
    from brindle.profiles import existing_profiles, kind_of

    pin = session_switch.routing_pin(db, caller_id)
    cfg = load_repo_config(repo_root).allowing(session_switch.excluded_choice(db, caller_id, repo_root))
    ctx = _policy_context(db, caller_id, policy)
    model_fields = ctx.get("model_fields")

    def unavailable(name):
        if require_available:
            return _unavailable(name, cfg, repo_root, workspace=ctx.get("workspace"),
                                resolved=model_fields(name) if model_fields else None,
                                caller=caller_id or None, role=who)
        return None

    def session_profiles(names):
        return cascade.on_provider(existing_profiles(names, repo_root), repo_root, pin)

    def candidates_for_session(names):
        return [n for n in session_profiles(names) if not unavailable(n)]

    def info(name: str) -> str:
        return model_cost_info(name, cfg, repo_root, resolved=model_fields(name) if model_fields else None)

    who = routed_agent(agent, repo_root) if agent else None
    if requested and weight and (named := routed_agent(requested.strip(), repo_root)):
        who, requested = named, None
    options: dict = {"design_heavy": True} if design_heavy else {}
    weights = _goal_weights(db, caller_id, repo_root, goal)
    if weights is not None:
        options["goal"] = weights
    weight_order = {"light": 0, "medium": 1, "heavy": 2, "advanced": 3, "reasoning": 3, "complex": 3}
    ceiling = cfg.max_weight if (cfg.max_weight and cfg.max_weight in weight_order) else None
    if max_tier in weight_order and (ceiling is None or weight_order[max_tier] < weight_order[ceiling]):
        ceiling = max_tier

    if requested:
        req = requested.strip()
        if pin and existing_profiles([req], repo_root) and load_profile(req, repo_root).provider != pin:
            raise AutopilotError(f"cannot use {req!r}: session is pinned to {pin}")
        if ceiling and weight_order[profile_weight(req, cfg, repo_root)] > weight_order[ceiling]:
            raise AutopilotError(f"profile {req!r} exceeds configured max_weight {ceiling!r}")
        name = req
        if why is not None:
            why.append(f"Requested worker → {info(name)}")
    else:
        name = ""

    learned = automatic = False     # automatic: nobody named the unsized pick
    routed: dict = {}
    defer = None if weight else manual_saving(db, repo_root, model_fields)
    root = root_of(db, caller_id) if caller_id and (not name or defer) else None
    saving = bool(root and cfg.make_it_last and db.session_token_saving(root))
    if not name:
        pending = next((m for m in db.milestones(root or "") if m.status != "passed"), None)
        m_profile, person_pick = model_choice.milestone_profile(db, root, pending, repo_root) if pending else (None, False)
        if m_profile and weight:
            if who is None and (milestone_agent := routed_agent(m_profile, repo_root)):
                who = milestone_agent
            elif why is not None and who is None:
                why.append(f"weight {weight} overrides milestone profile {m_profile}")
        elif m_profile and (not (pin or require_available) or candidates_for_session([m_profile])):
            if ceiling and weight_order[profile_weight(m_profile, cfg, repo_root)] > weight_order[ceiling]:
                candidates = candidates_for_session([*cfg.routing.get(ceiling, []), cfg.default_agent])
                name = next(iter(candidates), "")
                automatic = bool(name and defer)
                if name and why is not None:
                    why.append(f"Milestone worker {m_profile} capped to {info(name)} by max_weight {ceiling}")
            else:
                name = m_profile
                if why is not None:
                    source = model_choice.REQUESTED if person_pick else "Milestone worker"
                    why.append(f"{source} → {info(name)}")
    if not name:
        from brindle import learning
        from brindle.config import normalize_weight

        if weight:
            norm_weight = normalize_weight(weight)
            if norm_weight not in WEIGHTS:
                raise AutopilotError(f"weight must be one of {', '.join(WEIGHTS)}, not {weight!r}")
            weight = norm_weight
            if who is None:   # nobody named, no agent milestone: the repo's default agent does it
                who = routed_agent(cfg.default_agent, repo_root)
            if ceiling and weight_order[weight] > weight_order[ceiling]:
                orig_weight = weight
                weight = ceiling
                if why is not None:
                    why.append(f"weight {orig_weight} capped to {weight} by max_weight")
            if files and all(f.startswith("docs/") or f.endswith(".md") for f in files):
                if weight in ("advanced", "reasoning", "heavy"):
                    orig_demote = weight
                    weight = "medium"
                    if why is not None:
                        why.append(f"weight demoted from {orig_demote} to medium (docs only)")
                elif weight == "medium":
                    weight = "light"
                    if why is not None:
                        why.append("weight demoted from medium to light (docs only)")
                docs_cap = weight
                if ceiling is None or weight_order[docs_cap] < weight_order[ceiling]:
                    ceiling = docs_cap
            from brindle import budget

            gate = budget.Gate(db, cfg, repo_root, caller_id)
            budget_reason = gate.unavailable_reason
            if budget_reason:
                picked, learned, note = None, False, ""
            else:
                picked, learned, note = _route_by_weight(db, cfg, repo_root, weight, task, files, routed, gate,
                                                         ceiling=ceiling, policy=ctx, pin=pin,
                                                         agent=who, saving=saving, **options)
            quota_waits = routed.get("quota_waits", ())
            if budget_reason or routed.get("over_budget"):
                message = (f"Not started: {budget_reason}." if budget_reason
                           else budget.refusal(routed["over_budget"], quota_waits=quota_waits))
                try:
                    need_user(db, root_of(db, caller_id), message)
                except Exception:  # noqa: BLE001 - no autopilot session: the refusal is the answer
                    pass
                raise AutopilotError(message)
            if not picked and routed.get("policy_refusal"):
                message = f"Not started: the repo's policy refused it: {routed['policy_refusal']}"
                raise AutopilotError("\n".join([message, *quota_waits]))
            if not picked:
                # The cascade checked every profile this task may use: nothing unchecked stands in.
                where = f"no permissible agent profile under max_weight {ceiling!r}" if ceiling \
                    else "no agent profile"
                raise RouteUnavailable(f"{where} can take a {weight} task now: {note}")
            name = picked
            if why is not None:
                why.append(f"{note} (as {who})" if who else note)
        if not name:
            automatic = True
            defaults = candidates_for_session([cfg.default_agent, *cfg.learning_candidates])
            default = next(iter(defaults), None) if pin else cfg.default_agent
            learner_options = dict(options)
            if pin:
                learner_options["candidates"] = candidates_for_session(cfg.learning_candidates or cfg.routing.get("medium", []))
            if caller_id:
                learner_options["agent_id"] = caller_id
            name = learning.choose(db, cfg, repo_root, task, files, weight=weight,
                                   default=default, **learner_options) or ""
            learned = bool(name)
            name = next(iter(candidates_for_session([name]) or defaults), "")
            if not name or not cfg.routing_allows(name, design_heavy):
                fallback_tier = "advanced" if name else "medium"
                name, learned, note = _route_by_weight(
                    db, cfg, repo_root, ceiling or fallback_tier, task, files, routed,
                    ceiling=ceiling, policy=ctx, pin=pin, **options)
                if not name:
                    message = f"no available agent profile: {note}"
                    if routed.get("policy_refusal") or routed.get("over_budget"):
                        raise AutopilotError(message)
                    raise RouteUnavailable(message)
                if why is not None:
                    why.append(note)
            if ceiling and weight_order[profile_weight(name, cfg, repo_root)] > weight_order[ceiling]:
                candidates = candidates_for_session([*cfg.routing.get(ceiling, []), cfg.default_agent])
                if candidates:
                    if why is not None:
                        why.append(f"fallback profile {name} capped to {info(candidates[0])} by max_weight {ceiling}")
                    name = candidates[0]
            routed.setdefault("baseline", default or name)
        routed["prior"] = learned and learning.used_prior(cfg, repo_root)
    if (saving and automatic) or defer:
        # An unsized role keeps its instructions on another model. A pinned
        # profile's instructions cannot move separately from its model.
        role = routed_agent(name, repo_root)
        if role or (automatic and kind_of(name, repo_root) == "model"):
            low = _saving_forecast(name, repo_root, model_fields(name) if model_fields else None,
                                   time.time()) if saving else None
            if (low and low.state == "shortfall") or (defer and defer(name)):
                from brindle import budget

                gate = budget.Gate(db, cfg, repo_root, caller_id)
                if not gate.unavailable_reason:
                    preference: dict = {}
                    doer = who or role
                    alternative, _, note = _route_by_weight(
                        db, cfg, repo_root, profile_weight(name, cfg, repo_root), task, files, preference, gate,
                        ceiling=ceiling, policy=ctx, pin=pin, agent=doer, saving=saving, saving_from=name,
                        **options)
                    if alternative and preference.get("token_saving"):
                        name, learned, who = alternative, False, doer or who
                        routed.update(token_saving=True, prior=False)
                        if why is not None:
                            why.append(f"{note} (as {doer})" if doer else note)
    if ceiling and weight_order[profile_weight(name, cfg, repo_root)] > weight_order[ceiling]:
        tiers = dict.fromkeys((ceiling, "medium", "light"))
        pool = dict.fromkeys(n for tier in tiers if weight_order[tier] <= weight_order[ceiling]
                             for n in cfg.routing.get(tier, []))
        permissible = [n for n in session_profiles(pool)
                       if weight_order[profile_weight(n, cfg, repo_root)] <= weight_order[ceiling]]
        if not permissible:
            raise AutopilotError(f"no permissible agent profile under max_weight {ceiling!r}")
        for candidate in permissible:
            reason = unavailable(candidate)
            if not reason:
                if why is not None:
                    why.append(f"profile {name} capped to {info(candidate)} by max_weight {ceiling}")
                name = candidate
                break
        else:
            raise RouteUnavailable(f"no available agent profile under max_weight {ceiling!r}: {reason}")
    try:
        selected = load_profile(name, repo_root)
    except KeyError:
        raise AutopilotError(
            f"no agent profile named {name!r}; see list_agent_profiles, "
            "or pass weight and leave agent_profile out"
        ) from None
    from brindle.local_setup import memory_problem

    if problem := memory_problem(selected):
        tier = weight or profile_weight(name, cfg, repo_root)
        alternatives = list(dict.fromkeys([*cfg.routing.get(tier, []), *selected.fallback]))

        def available(candidate: str) -> bool:
            workspace = ctx.get("workspace")
            context = {"workspace": workspace, "resolved": model_fields(candidate)} if workspace else {}
            return not _unavailable(candidate, cfg, repo_root, weight=tier, caller=caller_id or None, role=who,
                                    **context)

        standing_fable = model_choice.standing_fable(db, repo_root, weight, caller_id or None)
        replacement = next((n for n in cascade.on_provider(alternatives, repo_root, pin) if n != name and
                            cfg.routing_allows(n, design_heavy, standing_fable=standing_fable) and
                            (not ceiling or weight_order[profile_weight(n, cfg, repo_root)] <= weight_order[ceiling]) and
                            available(n)), None)
        if replacement is None:
            raise AutopilotError(f"{problem}; no available fallback for {name}")
        if why is not None:
            why.append(f"{problem}; using {info(replacement)} instead of {name}")
        name, learned = replacement, False
    if decision is not None:
        decision.update(profile=name, learned=learned, weight=weight, agent=who,
                        prior=bool(routed.get("prior")),
                        baseline=routed.get("baseline", name) if learned else name,
                        demoted_from=routed.get("demoted_from"))
        if model_fields and (resolved := model_fields(name)):
            decision["resolved"] = resolved
        if routed.get("token_saving"):
            decision["token_saving"] = True
    if why is not None:
        info_str = info(name)
        if info_str and not any("cost tier" in w for w in why):
            why.append(info_str)
    return name, learned


def routed_agent(name: str | None, repo_root: str) -> str | None:
    """``name``'s current id when it is an agent that task routing joins to a
    model by job size (a profile built on developer with no model of its
    own), else None: a model, a pinned profile, a reviewer, supervisor or
    helper, or no such profile runs as itself."""
    from brindle import profiles

    if not name:
        return None
    try:
        if profiles.kind_of(name, repo_root) != "agent":
            return None
        if profiles.agent_root(name, repo_root) != "developer" or \
                profiles.base_role(name, repo_root) == "helper":
            return None
        return profiles.current_name(name, repo_root)
    except (KeyError, profiles.ProfileError):
        return None


def resolve_profile(db: DB, caller_id: str, repo_root: str, requested: str | None = None,
                    task: str | None = None, files: list[str] | None = None) -> str:
    """``choose_profile`` without the learned flag."""
    return choose_profile(db, caller_id, repo_root, requested, task, files)[0]


# agent_marks: [occurrence, scope, memory] of the open question; ``memory`` (need_user's) is
# {"asked_in": the repo_key of the asker's repo, which its answer is kept for (None: it couldn't be
# told), "choice": whether that may be reused, "note": why it is asked again,
# "card_ref": the PR approval that can take over a fallback question, as pr_ready:<branch>,
# "card_opened_at": when that PR opened, for the asker to confirm it is the answer}.
_ACTIVE_QUESTION = "inbox-active-question"
# agent_marks: the question a chat message released, with the person's words since ("complete":
# whether they include the whole answer) and whose session it was ("owner").
# Cleared when the agent confirms the answer (need_user(answered=true)) or asks another question.
_REPLIED_QUESTION = "inbox-replied-question"
# The open question (_ACTIVE_QUESTION's value) its supervisor was already told to work beside.
QUESTION_NUDGED = "question-nudged"


def _question_scope(db: DB, root_id: str, question: str) -> str:
    ap = db.get_autopilot(root_id)
    agent = db.get_agent(root_id)
    ws = db.get_workspace(agent.workspace_id) if agent else None
    scope = (ap.goal if ap else None, ap.offer_goal_at if ap else None, ws.branch if ws else None, question.strip())
    return hashlib.sha256(json.dumps(scope).encode()).hexdigest()


def _active_question(db: DB, root_id: str) -> tuple[str, str] | None:
    value = db.mark(root_id, _ACTIVE_QUESTION)
    if value and value.startswith("["):
        occurrence, scope, *_ = json.loads(value)
        return occurrence, scope
    return None


def _question_memory(db: DB, root_id: str, occurrence: str) -> dict:
    """What need_user kept with the open question ``occurrence``, {} when nothing."""
    value = db.mark(root_id, _ACTIVE_QUESTION)
    parts = json.loads(value) if value and value.startswith("[") else []
    return parts[2] if len(parts) > 2 and parts[0] == occurrence else {}


def _replied_question(db: DB, root_id: str) -> dict | None:
    value = db.mark(root_id, _REPLIED_QUESTION)
    return json.loads(value) if value else None


def _question_place(db: DB, root_id: str) -> list:
    """The goal and branch a question is about. Rewording the goal keeps it (set_goal)."""
    ap, agent = db.get_autopilot(root_id), db.get_agent(root_id)
    ws = db.get_workspace(agent.workspace_id) if agent else None
    return [ap.offer_goal_at if ap else None, ws.branch if ws else None]


def linked_question(db: DB, root_id: str, ref: str) -> tuple[str, str | None] | None:
    """The binding (inbox_question) of question ``ref``, asked again if only the
    person's typing closed it. ``user_spoke`` takes whatever they type as their
    reply, but "visualize please" is no answer: the agent showing them that same
    question says so. The question keeps the references it had before (``refs``),
    the only ones its agent knows. None once it was answered, dismissed or replaced,
    under another goal or branch, or while something else (a usage pause, brindle's own block)
    holds the session: asking again would undo that."""
    def named(occurrence: str, memory: dict) -> bool:
        return ref in [f"{root_id}:{o}" for o in (occurrence, *memory.get("refs", ()))]

    if current := inbox_question(db, root_id):
        return (inbox_question(db, root_id, asked_only=True)
                if named(current[0], _question_memory(db, root_id, current[0])) else None)
    replied = _replied_question(db, root_id)
    if not replied or not replied["question"] or not named(replied["occurrence"], replied["memory"]):
        return None
    from brindle.service.inbox import question_was_dismissed

    ap, agent = db.get_autopilot(root_id), db.get_agent(root_id)
    if (ap is None or agent is None or ap.state != "running" or replied.get("dismissed")
            or question_was_dismissed(db, agent, replied["occurrence"])      # its Inbox card, after they typed
            or replied["memory"].get("place") != _question_place(db, root_id)):
        return None
    memory = {**replied["memory"], "refs": [*replied["memory"].get("refs", ()), replied["occurrence"]]}
    need_user(db, root_id, replied["question"], ask=True, asked_by=replied["asked_by"], memory=memory)
    return inbox_question(db, root_id, asked_only=True)


def question_occurrences(db: DB, root_id: str, occurrence: str) -> list[str]:
    """``occurrence`` of the open question, and those it had before it was asked again."""
    return [occurrence, *_question_memory(db, root_id, occurrence).get("refs", ())]


def asked_again(db: DB, root_id: str, occurrence: str) -> str | None:
    """For the question's card: the person's related earlier answer and why it didn't settle this."""
    return _question_memory(db, root_id, occurrence).get("note")


def question_card_ref(db: DB, root_id: str, occurrence: str) -> str | None:
    """The Inbox card named when this fallback question was asked."""
    return _question_memory(db, root_id, occurrence).get("card_ref")


def _answer_airgap(db: DB, memory: dict) -> bool:
    """Keep the asker's air gap if it held at the question or any part of the reply."""
    from brindle import answer_reuse

    if memory.get("airgap") is not False or not memory.get("workspace"):
        return True
    ws = db.get_workspace(memory["workspace"])
    return ws is None or answer_reuse.air_gapped(ws, session=memory["session"])


def _remember_answer(db: DB, root_id: str, question: str | None, answer: str | None, memory: dict,
                     *, complete: bool = False, replied_as: str | None = ..., said_at: float | None = None) -> None:
    """Keep ``answer`` (None: there was none; empty: what it was isn't known,
    which still replaces an older one) for the repo the question was asked in."""
    if question and answer is not None:
        knowledge.remember_answer(db, memory.get("asked_in"), question, answer, session=root_id,
                                  choice=bool(memory.get("choice")), whole=complete,
                                  airgap=_answer_airgap(db, memory), replied_as=replied_as, said_at=said_at)


def _question_asker_live(db: DB, root_id: str, asked_by: str | None) -> bool:
    from brindle import agents, view

    agent = db.get_agent(asked_by or root_id)
    return (agent is not None and not agents._closed(agent) and not view.past_worker(agent)
            and agent.status not in ("failed", "exited") and root_of(db, agent.id) == root_id)


def repeated_inbox_question(db: DB, root_id: str, question: str) -> tuple[str, str] | None:
    """Return the reference and original asker for a matching open question."""
    current = inbox_question(db, root_id, asked_only=True)
    active = _active_question(db, root_id)
    if (current and active == (current[0], _question_scope(db, root_id, question))
            and _question_asker_live(db, root_id, current[1])):
        return f"{root_id}:{current[0]}", current[1] or root_id
    return None


def bind_question_card(db: DB, root_id: str, question: str, asker: str, ref: str) -> None:
    """Attach an open PR card to the asker's existing question without replacing it."""
    from brindle.service.inbox import question_was_dismissed

    with db.tx() as c:
        current = repeated_inbox_question(db, root_id, question)
        if current is None or current[1] != asker:
            return
        occurrence, scope = _active_question(db, root_id)
        agent = db.get_agent(root_id)
        if agent and not question_was_dismissed(db, agent, occurrence):
            kept = _question_memory(db, root_id, occurrence)
            if kept.get("card_ref") != ref:
                DB.set_mark_tx(c, root_id, _ACTIVE_QUESTION, json.dumps([occurrence, scope, {**kept, "card_ref": ref}]))
                bus.publish(db, "inbox.changed")    # the card shown already stands in for it


def need_user(db: DB, root_id: str, question: str, ask: bool = False, *, asked_by: str | None = None,
              memory: dict | None = None) -> str | None:
    """Block autopilot on ``question``. brindle's own blocks (credentials,
    budget) stop the whole session until the user replies; a supervisor's
    question (``ask``) holds only the work that depends on it, until the
    supervisor says it's answered. ``memory``: kept with it (_ACTIVE_QUESTION)."""
    note = question.strip() if ask else question.strip()[:500]
    with (nullcontext(db.conn) if db.conn.in_transaction else db.tx()) as c:
        if ask:
            scope = _question_scope(db, root_id, question)
            previous = inbox_question(db, root_id, questions=[question], asked_only=True)
            active = _active_question(db, root_id)
            # A prefix match can bind a legacy card, but a renewed ask stores the full text.
            if (previous and same_question(db.get_autopilot(root_id).question, question)
                    and _question_asker_live(db, root_id, previous[1])):
                from brindle.service.inbox import question_was_dismissed

                agent = db.get_agent(root_id)
                if agent and not question_was_dismissed(db, agent, previous[0]):
                    if active == (previous[0], scope):
                        kept = _question_memory(db, root_id, previous[0])
                        updated = kept.copy()
                        if ((ref := (memory or {}).get("card_ref"))
                                and (previous[1] or root_id) == (asked_by or root_id)):
                            updated["card_ref"] = ref
                        if (previous[1] or root_id) == (asked_by or root_id) and updated.pop("card_opened_at", None):
                            bus.publish(db, "inbox.changed")        # the open PR didn't answer it: shown again
                        if kept.get("choice") and not (memory or {}).get("choice"):
                            # Asked again as possible leave for an action: its answer is no longer reusable.
                            updated["choice"] = False
                        if updated != kept:
                            DB.set_mark_tx(c, root_id, _ACTIVE_QUESTION,
                                           json.dumps([previous[0], scope, updated]))
                        return None
                    if active is None:
                        DB.set_mark_tx(c, root_id, _ACTIVE_QUESTION, json.dumps([previous[0], scope, memory or {}]))
                        return None
        db.update_autopilot(root_id, state="blocked", note=note, nudges=0,
                            question=note if ask else None, nudged_time=time.time(),
                            question_asked_by=asked_by if ask and asked_by != root_id else None)
        occurrence = inbox_question(db, root_id) if ask else None
        if occurrence:
            if previous and occurrence[0] == previous[0]:
                # The full text or scope changed outside the fields that normally advance the token.
                c.execute("INSERT INTO inbox_occurrences (source, generation) VALUES (?, 1) "
                          "ON CONFLICT(source) DO UPDATE SET generation=generation+1", (f"question:{root_id}",))
                occurrence = inbox_question(db, root_id)
            kept = {**(memory or {}), "place": _question_place(db, root_id)}
            DB.set_mark_tx(c, root_id, _ACTIVE_QUESTION, json.dumps([occurrence[0], scope, kept]))
            DB.set_mark_tx(c, root_id, _REPLIED_QUESTION, None)
            db.remember_inbox_question_time(root_id)
        bus.publish_agent(db, "autopilot.need_user", root_id, question=note, ask=ask)
    return f"{root_id}:{occurrence[0]}" if occurrence else None


def wait_on(db: DB, root_id: str, pid: int | None = None, until: float | None = None,
            note: str = "", path: str | None = None) -> None:
    """Declare a session or worker wait; any supplied completion condition ends it."""
    if pid is None and until is None and not path:
        raise AutopilotError("Give a pid, an until Unix timestamp, or a completion file path.")
    if pid is not None and not 0 < pid <= 2**31 - 1:
        raise AutopilotError("pid must be a positive process id.")
    if until is not None and (not math.isfinite(until) or until < 0):
        raise AutopilotError("until must be a finite Unix timestamp in seconds.")
    raw = json.dumps({"pid": pid, "until": until, "path": path or None, "note": note.strip()[:500]})
    created = db.set_declared_wait(root_id, note=note, pid=pid, until=until, path=path, raw_json=raw)
    if created:
        agent = db.get_agent(root_id)
        if agent is not None and agent.mode != "interactive":
            db.set_status(agent.id, "waiting")
            if pid is None:
                try:
                    from brindle import tasks

                    tasks.start_with_room(db)
                except Exception:  # noqa: BLE001
                    pass


def _wait_deadline(until: float) -> str:
    try:
        return time.strftime("%Y-%m-%d %H:%M", time.localtime(until))
    except (OverflowError, OSError, ValueError):
        return f"{until:g} Unix time"


def wait_summary(ap: object) -> str | None:
    from brindle.db import AgentWait

    if ap is None:
        return None
    if isinstance(ap, AgentWait):
        parts = []
        if ap.pid is not None:
            parts.append(f"pid {ap.pid}")
        if ap.until is not None:
            parts.append(f"until {_wait_deadline(ap.until)}")
        if ap.path:
            parts.append(f"file {ap.path}")
        label = ap.command or ap.description or "outside job"
        return f"waiting on {label} ({', '.join(parts)})" if parts else f"waiting on {label}"
    if not getattr(ap, "external_wait", None):
        return None
    wait = json.loads(ap.external_wait)
    parts = []
    if wait["pid"] is not None:
        parts.append(f"pid {wait['pid']}")
    if wait["until"] is not None:
        parts.append(f"until {_wait_deadline(wait['until'])}")
    if wait["path"]:
        parts.append(f"file {wait['path']}")
    return f"waiting on {wait['note'] or 'outside job'} ({', '.join(parts)})"


def agent_wait_display(wait: object, now: float | None = None) -> str | None:
    """Format an active ``AgentWait`` as ``"waiting on <description> (N min)"``."""
    if wait is None:
        return None
    now = time.time() if now is None else now
    mins = max(0, int((now - float(getattr(wait, "since", now))) // 60))
    job_id = getattr(wait, "job_id", None) if getattr(wait, "kind", None) == "job" else None
    fallback = f"job {job_id}" if job_id else "background task"
    desc = getattr(wait, "description", None) or getattr(wait, "command", None) or fallback
    return f"waiting on {desc} ({mins} min)"


def wait_ended(db: DB, ap: object, now: float | None = None) -> str | None:
    """Queue one durable completion notice from either a Stop hook or sweep."""
    from brindle import agents, identity_lock, procs
    from brindle.db import AgentWait

    now = time.time() if now is None else now
    if isinstance(ap, Autopilot):
        if not ap.external_wait:
            return None
        wait = json.loads(ap.external_wait)
        ended = ((wait["until"] is not None and now >= wait["until"])
                 or (wait["path"] is not None and Path(wait["path"]).exists())
                 or (wait["pid"] is not None and not procs.alive(wait["pid"])))
        if not ended:
            return None
        identity_lock.ensure(agents.get(db, ap.root_id))
        note = f": {wait['note']}" if wait["note"] else ""
        message = f"{WAIT_ENDED_HEAD}{note}. Continue with the next step."
        return message if db.finish_external_wait(ap.root_id, ap.external_wait, now, message) else None

    if isinstance(ap, AgentWait):
        if ap.kind == "job":
            return None
        w = ap
        agent_id = w.agent_id
    elif isinstance(ap, Agent):
        agent_id = ap.id
        w = db.get_agent_wait(agent_id, kind="declared")
    elif isinstance(ap, str):
        agent_id = ap
        w = db.get_agent_wait(agent_id, kind="declared")
    else:
        return None
    if w is None or w.kind != "declared":
        pilot_row = db.get_autopilot(agent_id)
        if pilot_row is not None and pilot_row.external_wait:
            return wait_ended(db, pilot_row, now=now)
        return None
    ended = ((w.until is not None and now >= w.until)
             or (w.path is not None and Path(w.path).exists())
             or (w.pid is not None and not procs.alive(w.pid)))
    if not ended:
        return None
    identity_lock.ensure(agents.get(db, agent_id))
    label = w.command if w.command is not None else w.description
    note = f": {label}" if label else ""
    message = f"{WAIT_ENDED_HEAD}{note}. Continue with the next step."
    return message if db.finish_agent_wait(agent_id, w.since, now, message) else None


_CARD_WAIT = "autopilot-card-wait"


def wait_for_card(db: DB, root_id: str, ref: str, asker: str) -> bool:
    """Hold Stop nudges while the Inbox card itself is the person's question.
    A prompt still with its worker's supervisor becomes theirs if that is who asks."""
    from brindle.service import inbox

    if inbox.card_open(db, root_id, ref, handed_by=asker) is not inbox.CardState.OPEN:
        return False
    with db.tx() as c:
        if ref not in (refs := _card_waits(db, root_id)):
            DB.set_mark_tx(c, root_id, _CARD_WAIT, json.dumps([*refs, ref]))
    return True


def _card_waits(db: DB, root_id: str) -> list[str]:
    """The refs of the cards the session waits on: it can hand over several decisions."""
    return json.loads(db.mark(root_id, _CARD_WAIT) or "[]")


def _waiting_for_card(db: DB, root_id: str) -> bool:
    from brindle.service import inbox

    # A transient lookup failure must not erase the session's wait.
    closed = {ref for ref in _card_waits(db, root_id)
              if inbox.card_open(db, root_id, ref) is inbox.CardState.CLOSED}
    if not closed:
        return bool(_card_waits(db, root_id))
    with db.tx() as c:      # only those: another card may have been handed over meanwhile
        left = [ref for ref in _card_waits(db, root_id) if ref not in closed]
        DB.set_mark_tx(c, root_id, _CARD_WAIT, json.dumps(left) if left else None)
    return bool(left)


def _asked_on_card(db: DB, root_id: str) -> bool:
    """Whether an Inbox card stands in for the session's open question (or may: unknown)."""
    from brindle.service import inbox

    question = inbox_question(db, root_id, asked_only=True)
    if not question:
        return False
    ref = question_card_ref(db, root_id, question[0])
    return (confirming_pr(db, root_id, question[0])
            or bool(ref) and inbox.card_open(db, root_id, ref) is not inbox.CardState.CLOSED)


def confirming_pr(db: DB, root_id: str, occurrence: str) -> bool:
    """Whether the question's PR just opened and its asker is still to say if that
    answers it. Unconfirmed, the question is back in the Inbox after CARD_CONFIRM_SECONDS."""
    opened = _question_memory(db, root_id, occurrence).get("card_opened_at")
    return opened is not None and 0 <= time.time() - opened < CARD_CONFIRM_SECONDS


def return_unconfirmed_questions(db: DB) -> None:
    """Every sweep: put back the questions whose asker never said the opened PR
    answers them, and say so: the app re-reads its Inbox only on an event."""
    for row in db.conn.execute("SELECT agent_id, value FROM agent_marks WHERE kind = ? AND value LIKE '%card_opened_at%'",
                               (_ACTIVE_QUESTION,)).fetchall():
        occurrence, scope, memory = json.loads(row["value"])
        if "card_opened_at" not in memory or confirming_pr(db, row["agent_id"], occurrence):
            continue
        del memory["card_opened_at"]
        with db.tx() as c:
            back = c.execute("UPDATE agent_marks SET value = ? WHERE agent_id = ? AND kind = ? AND value = ?",
                             (json.dumps([occurrence, scope, memory]), row["agent_id"], _ACTIVE_QUESTION, row["value"])).rowcount
        if back:
            bus.publish(db, "inbox.changed")


# agent_marks: who to tell about a branch's next PR (need_user's pr_ready refs), as [agent, branch, when it
# asked, the PR's URL once it is open].
_PR_ASKERS = "pr-askers"


def _pr_askers(db: DB, root_id: str) -> list[list]:
    return json.loads(db.mark(root_id, _PR_ASKERS) or "[]")


def _keep_pr_askers(db: DB, root_id: str, askers: list[list]) -> None:
    DB.set_mark_tx(db.conn, root_id, _PR_ASKERS, json.dumps(askers) if askers else None)


def tell_when_pr_opens(db: DB, root_id: str, branch: str, asker: str) -> None:
    with (nullcontext() if db.conn.in_transaction else db.tx()):
        askers = _pr_askers(db, root_id)
        if not any(a == asker and b == branch and url is None for a, b, _, url in askers):
            _keep_pr_askers(db, root_id, [*askers, [asker, branch, time.time(), None]])


def tell_pr_askers(db: DB, root_id: str | None = None) -> None:
    """Tell those waiting on a branch's PR that it is open. Read from the recorded PRs (``session_prs``),
    as one opens and every sweep, so neither the path that opened it nor a restart can lose it."""
    for (root,) in db.conn.execute("SELECT agent_id FROM agent_marks WHERE kind = ? AND agent_id = COALESCE(?, agent_id)",
                                   (_PR_ASKERS, root_id)).fetchall():
        with (nullcontext() if db.conn.in_transaction else db.tx()):
            prs = {r["branch"]: r for r in db.conn.execute(
                "SELECT branch, url, opened_at, merged_at FROM session_prs WHERE root_id = ? AND url IS NOT NULL", (root,))}
            askers = _pr_askers(db, root)
            # The URL is kept first: an asker that is paused may come back to another PR on the branch.
            for entry in askers:
                _, branch, since, url = entry
                if url is None and (pr := prs.get(branch)) and (pr["merged_at"] is None or pr["opened_at"] >= since):
                    entry[3] = pr["url"]
            _keep_pr_askers(db, root, askers)
        for entry in askers:
            if entry[3]:
                _tell_pr_asker(db, root, entry)


def _tell_pr_asker(db: DB, root_id: str, entry: list) -> None:
    """Only the asker knows whether an open PR answers them (they may have asked about merging),
    so a question they posted stays open, out of the Inbox for a while (confirming_pr)."""
    from brindle import agents, tmux

    asker, branch, _, url = entry

    def asked() -> str | None:
        question = inbox_question(db, root_id, asked_only=True)
        if (question and (question[1] or root_id) == asker
                and question_card_ref(db, root_id, question[0]) == f"pr_ready:{branch}"):
            return question[0]
        return None

    occurrence = asked()

    def claim() -> bool:
        askers = _pr_askers(db, root_id)
        if entry not in askers:
            return False
        _keep_pr_askers(db, root_id, [e for e in askers if e != entry])
        if occurrence and asked() == occurrence:
            memory = {k: v for k, v in _question_memory(db, root_id, occurrence).items() if k != "card_ref"}
            DB.set_mark_tx(db.conn, root_id, _ACTIVE_QUESTION, json.dumps(
                [*_active_question(db, root_id), {**memory, "card_opened_at": time.time()}]))
            bus.publish(db, "inbox.changed")
        return True

    said = f"[brindle] The PR you named in need_user was opened: {url}. That isn't the person's approval of anything else. "
    said += (f"If it answers your open question, call need_user(answered=true, ref='{root_id}:{occurrence}'). If not (you "
             "asked about merging it, say), call need_user again with the same question and no ref, which shows it to them again."
             if occurrence else "Carry on with what waited for it. If you asked about something else (merging it, say), "
             "call need_user again without ref.")
    try:
        agents.send_system_message_once(db, asker, said, claim)
    except (agents.AgentError, tmux.TmuxError, OSError):    # paused, say: kept for a later sweep
        log.info("brindle: couldn't tell %s that its PR is open", asker)


def held(ap: Autopilot) -> bool:
    """Autopilot waits on the supervisor's open question, and nothing has
    blocked it since (that would have replaced the note)."""
    return ap.state == "blocked" and bool(ap.question) and ap.question == ap.note


def _release_answered_question(db: DB, root_id: str, *, dismissed: bool = False) -> None:
    DB.set_mark_tx(db.conn, root_id, _ACTIVE_QUESTION, None)
    db.update_autopilot(root_id, state="running", note=None, question=None, nudges=0,
                        nudged_at=None, nudged_time=None)
    bus.publish_agent(db, "autopilot.answered", root_id, dismissed=dismissed)


def answered(db: DB, root_id: str, *, asked_by: str | None = None, answer: str = "",
             occurrence: str | None = None) -> bool:
    """The agent says its question is answered. The answer kept is the person's
    own words when they replied in chat, else ``answer``, the agent's report of it.
    ``occurrence``: only that question, not one asked since."""
    from brindle import signin_pause

    with (nullcontext() if db.conn.in_transaction else db.tx()):
        question = inbox_question(db, root_id, asked_only=True)
        replied = None if question else _replied_question(db, root_id)
        owner = (question[1] or root_id) if question else replied["asked_by"] if replied else None
        if asked_by not in (None, root_id, owner):
            return False
        if occurrence and occurrence != (question[0] if question else replied["occurrence"] if replied else None):
            return False
        if question:
            # Only the agent's report: brindle saw nobody give it, and the question this call
            # finds open need not be the one they answered. Whose it is can't be told.
            _remember_answer(db, root_id, db.get_autopilot(root_id).question, answer,
                             _question_memory(db, root_id, question[0]), complete=bool(answer),
                             replied_as=None)
        elif replied:
            words, memory = replied["words"], replied["memory"]
            complete = (replied.get("complete") is True
                        and replied.get("owner") == signin_pause.recorded_identity(root_id))
            _remember_answer(db, root_id, replied["question"], words, memory, complete=complete,
                             replied_as=replied.get("account"), said_at=replied.get("at"))
            DB.set_mark_tx(db.conn, root_id, _REPLIED_QUESTION, None)
        if question or asked_by in (None, root_id):
            _release_answered_question(db, root_id)
    return True


def same_question(left: str, right: str) -> bool:
    """A CLI may wrap the same words differently from the original question."""
    return left.split() == right.split()


def inbox_question(db: DB, root_id: str, *, questions: list[str] | None = None,
                   asked_only: bool = False, asked_before: float | None = None) -> tuple[str, str | None] | None:
    """The request ID and worker who asked, optionally matching the question's words."""
    from brindle.sessions import HANDED_AWAY

    row = db.conn.execute(
        "SELECT COALESCE(o.generation, 0) AS generation, ap.question, ap.note, ap.nudged_time, "
        "asker.asked_by, timing.asked_at "
        "FROM autopilot ap "
        "LEFT JOIN inbox_occurrences o ON o.source='question:' || ap.root_id "
        "LEFT JOIN inbox_question_askers asker ON asker.root_id=ap.root_id "
        "LEFT JOIN inbox_question_times timing ON timing.root_id=ap.root_id AND timing.generation=COALESCE(o.generation, 0) "
        "WHERE ap.root_id=? AND ap.state='blocked'", (root_id,),
    ).fetchone()
    if row is None or (row["note"] or "").startswith(HANDED_AWAY):
        return None
    if asked_only and not row["question"]:
        return None
    if questions is not None:
        stored = row["question"]
        if not stored:
            return None
        if not any(same_question(stored, q) for q in questions):
            if len(stored) != 500:
                return None
            candidates = [q for q in questions if q.strip()[:500] == stored]
            if not candidates:
                return None
            value = db.mark(root_id, _ACTIVE_QUESTION)
            # Released prefix rows have no marker. Early development builds also
            # wrote a two-entry marker with the occurrence and original scope.
            if value is not None:
                parts = json.loads(value) if value.startswith("[") else []
                if (len(parts) != 2 or parts[0] != str(row["generation"])
                        or not any(_question_scope(db, root_id, q) == parts[1] for q in candidates)):
                    return None
    if asked_before is not None:
        asked_at = row["asked_at"] if row["asked_at"] is not None else row["nudged_time"]
        if asked_at is not None and asked_at < 0:
            # After a reminder, the timestamp records the reminder. Recover the original ask from the event.
            event = db.conn.execute(
                "SELECT ts, json_extract(payload, '$.question') AS question, json_extract(payload, '$.ask') AS ask "
                "FROM events WHERE agent_id=? AND kind='autopilot.need_user' ORDER BY id DESC LIMIT 1",
                (root_id,),
            ).fetchone()
            if event and event["ask"] and event["question"] == row["question"]:
                asked_at = event["ts"]
            else:
                # An older engine could remind only after the question had been open for this long.
                asked_at = -asked_at - QUESTION_REMINDER_DELAY
        if row["question"] != row["note"] or asked_at is None or asked_at > asked_before:
            return None
    return str(row["generation"]), row["asked_by"]


def settle_question(db: DB, root_id: str, occurrence: str, *, dismissed: bool = False,
                    asked_by: str | None = None, answer: str | None = None, complete: bool = False) -> None:
    """Release only the block the person answered or dismissed, keeping their ``answer``.
    No older visual of the question can still be answered: a session has one open
    choice visual at a time (visual_offers.authorize)."""
    with (nullcontext() if db.conn.in_transaction else db.tx()):
        question = inbox_question(db, root_id)
        if question == (occurrence, asked_by):
            _remember_answer(db, root_id, db.get_autopilot(root_id).question, answer,
                             _question_memory(db, root_id, occurrence), complete=complete)
            _release_answered_question(db, root_id, dismissed=dismissed)
        elif (question is None and (replied := _replied_question(db, root_id))
              and (replied["occurrence"], replied["asked_by"]) == (occurrence, asked_by or root_id)):
            if answer is None:      # dismissed after they typed: what they typed stays, for ``answered``
                DB.set_mark_tx(db.conn, root_id, _REPLIED_QUESTION, json.dumps({**replied, "dismissed": True}))
                return
            # A native supervisor's runner took the delivered answer in, as chat, before this.
            from brindle import signin_pause

            _remember_answer(db, root_id, replied["question"], answer, replied["memory"],
                             complete=complete and replied.get("owner") == signin_pause.recorded_identity(root_id),
                             replied_as=replied.get("account"), said_at=replied.get("at"))
            DB.set_mark_tx(db.conn, root_id, _REPLIED_QUESTION, None)


def user_spoke(db: DB, agent: Agent, words: str | None = None, *, complete: bool = False,
               said_at: float | None = None) -> None:
    """The user typed into the supervisor's chat: whatever blocked autopilot
    is theirs to have answered, so it may drive again. That includes the
    supervisor's open question: the user has replied and the conversation has
    moved on, and a supervisor that never calls ``answered`` would otherwise
    show "has a question" indefinitely. Nothing here re-arms a reminder
    (#209): brindle can't always tell the user from whatever else woke the
    chat. ``words``: what they typed, when brindle has exactly that. Whether it
    answered the question is the agent's to say, so it waits for ``answered``,
    secrets redacted. Complete means the delivery represents the whole input.
    ``said_at``: when they sent it, where it waited in a queue."""
    from brindle import attachments, session_sync, signin_pause

    if agent.parent_id is None:
        session_sync.on_session_use(db, agent.id)
    with (nullcontext() if db.conn.in_transaction else db.tx()):
        DB.set_mark_tx(db.conn, agent.id, _CARD_WAIT, None)     # like the question: a typed answer leaves its card open
        ap = db.get_autopilot(agent.id)
        if ap and ap.state in ("blocked", "stalled"):
            if held(ap):
                if question := inbox_question(db, agent.id, asked_only=True):
                    # One asked by an older brindle has no place: it was open until now, so it's this one.
                    memory = {"place": _question_place(db, agent.id), **_question_memory(db, agent.id, question[0])}
                    asked, whole = knowledge.kept_text(ap.question or "")
                    DB.set_mark_tx(db.conn, agent.id, _REPLIED_QUESTION, json.dumps(
                        {"occurrence": question[0], "question": asked, "asked_by": question[1] or agent.id,
                         "words": "", "complete": True, "owner": signin_pause.recorded_identity(agent.id),
                         "account": knowledge.account_since(memory.get("signin")),
                         "memory": memory if whole else {**memory, "choice": False}}))
                _release_answered_question(db, agent.id)
            else:
                db.update_autopilot(agent.id, state="running", note=None, question=None, nudges=0,
                                    nudged_at=None, nudged_time=None)
        elif ap:
            db.update_autopilot(agent.id, nudges=0)
        if replied := _replied_question(db, agent.id):
            replied["memory"]["airgap"] = _answer_airgap(db, replied["memory"])
            text = words or ""
            safe, whole = knowledge.kept_text(text) if complete and not attachments.has_reference(text) else ("", False)
            if replied.get("account") != knowledge.account_principal():
                replied["account"] = None    # replies from two accounts: whose answer it is can't be told
            said = f"{replied['words']}\n{safe}".strip()
            replied["complete"] = replied.get("complete") is True and whole and len(said) <= knowledge.ANSWER_CHARS
            replied["words"] = said if replied["complete"] else ""
            replied["at"] = said_at if said_at is not None else time.time()
            DB.set_mark_tx(db.conn, agent.id, _REPLIED_QUESTION, json.dumps(replied))


# -- checks ------------------------------------------------------------------


def tail(text: str, lines: int = OUTPUT_TAIL_LINES) -> str:
    out = text.rstrip().splitlines()
    return "\n".join(out[-lines:])


class CheckCancelled(Exception):
    """``cancel()`` turned true while a check command was running."""


KILL_WAIT = 5.0     # seconds to wait for a killed check's pipes to close
CANCEL_POLL = 1.0  # seconds between looks at ``cancel`` while a check runs


TIMED_OUT = "(timed out after"   # what run_check's output carries when it killed a run on its timeout


def _check_output(stdout: str, stderr: str) -> str:
    streams = [
        [line for line in text.splitlines() if "MallocStackLogging" not in line]
        for text in (stdout, stderr)
    ]
    half = OUTPUT_TAIL_LINES // 2
    stdout_budget = min(len(streams[0]), max(half, OUTPUT_TAIL_LINES - len(streams[1])))
    stderr_budget = OUTPUT_TAIL_LINES - stdout_budget
    stdout_tail = streams[0][-stdout_budget:] if stdout_budget else []
    stderr_tail = streams[1][-stderr_budget:] if stderr_budget else []
    return "\n".join(stdout_tail + stderr_tail)


def run_check(cmd: str, cwd: str, env: dict[str, str], timeout: int,
              cancel=None, *, full_output: bool = False, with_status: bool = False
              ) -> tuple[bool, str] | tuple[bool, str, bool]:
    """Run one check command, giving way to the person's apps when the
    machine is busy (``spawn.yielding``; never throttled, which would only make
    everything behind it wait longer). Returns (passed, the tail of its
    output, or all output with ``full_output``). ``cancel``, if given, is polled while the command runs; when it
    turns true the command is killed and ``CheckCancelled`` is raised.
    A command this platform's shell can't run (a repo config's check, a
    milestone set before that was refused) fails with the refusal, unrun.
    With ``with_status``, also return whether the command produced a verdict.
    In this mode a launch error is returned with its diagnostic."""
    try:
        passed, output, completed = _execute_check(cmd, cwd, env, timeout, cancel, full_output)
    except OSError as e:
        if not with_status:
            raise
        return False, f"$ {cmd}\n(crashed: {e})", False
    return (passed, output, completed) if with_status else (passed, output)


def _execute_check(cmd: str, cwd: str, env: dict[str, str], timeout: int,
                   cancel, full_output: bool) -> tuple[bool, str, bool]:
    refusal = spawn.check_refusal(cmd)
    if refusal:
        return False, f"$ {cmd}\nNot run: the check {refusal}", False
    process_env = {k: v for k, v in {**os.environ, **env}.items() if not k.startswith("MallocStackLogging")}
    if "BRINDLE_PUSHED_SHA" in env and "GH_REPO" in env:
        from brindle import github_prs

        process_env = github_prs.check_env(cwd, process_env)
    proc = spawn.start(
        spawn.yielding(cmd), cwd=cwd, env=process_env, stdout=subprocess.PIPE,
        stderr=subprocess.PIPE, text=True, stdin=subprocess.DEVNULL, start_new_session=True,
    )
    check_share.started(proc)
    if cancel is None:
        try:
            stdout, stderr = proc.communicate(timeout=timeout)
        except subprocess.TimeoutExpired:
            _kill_group(proc)
            try:
                proc.communicate(timeout=KILL_WAIT)
            except subprocess.TimeoutExpired:
                pass   # a grandchild still holds the pipes; don't hang on it
            return False, f"$ {cmd}\n(timed out after {timeout}s)", False
        returncode = proc.returncode
    else:
        deadline = time.monotonic() + timeout
        while True:
            try:
                stdout, stderr = proc.communicate(timeout=CANCEL_POLL)
                break
            except subprocess.TimeoutExpired:
                pass
            timed_out = time.monotonic() >= deadline
            if timed_out or cancel():
                _kill_group(proc)
                try:
                    proc.communicate(timeout=KILL_WAIT)
                except subprocess.TimeoutExpired:
                    pass   # a grandchild still holds the pipes; don't hang on it
                if timed_out:
                    return False, f"$ {cmd}\n(timed out after {timeout}s)", False
                raise CheckCancelled(cmd)
        returncode = proc.returncode
    if full_output:
        output = ((stdout or "") + (stderr or "")).rstrip()
    else:
        output = _check_output(stdout or "", stderr or "")
    status = "" if returncode == 0 else f"(exit {returncode})"
    completed = returncode >= 0 and returncode not in (126, 127)
    if not pidctl.WINDOWS and returncode - 128 in signal.valid_signals():
        completed = False
    return returncode == 0, "\n".join(p for p in (f"$ {cmd}", output, status) if p), completed


def _kill_group(proc: subprocess.Popen) -> None:
    try:
        pidctl.kill_tree(proc.pid)
    except (ProcessLookupError, PermissionError):
        proc.kill()


CHECKING_TIMEOUT = 900.0


def checking(ap: Autopilot, timeout: float = CHECKING_TIMEOUT) -> bool:
    """Whether a background milestone check is still running."""
    return bool(ap.checking_since) and time.time() - ap.checking_since < timeout


def set_checking(db: DB, root_id: str, on: bool) -> None:
    """Mark a background check as started or finished, and tell the app so its goal view refetches."""
    db.update_autopilot(root_id, checking_since=time.time() if on else None)
    bus.publish_agent(db, "autopilot.checking", root_id, checking=on)


def _detach(args: list[str]) -> None:
    """Start a brindle helper that outlives this process."""
    spawn.detach(args)


CHECK_QUEUED = "milestone-check-queued"
RECHECK_DEFERRED = "milestone-recheck-deferred"
MERGE_RECHECK_LIMIT = 5


def recheck_after_merge(db: DB, ws: Workspace, old: str | None, new: str | None) -> None:
    """Queue the merge's diff for the session that owns this checkout."""
    from brindle import session_sync

    if not old or not new or old == new:
        return
    for root in session_sync.supervisors(db, ws):
        home = db.get_workspace(root.workspace_id)
        ap = db.get_autopilot(root.id)
        if ap is None or home is None or workspace_config(home, session=True).recheck != "touched":
            continue
        attached = home.id != ws.id
        ms = db.milestones(root.id)
        settling = ap.state == "running" and ms and all(m.status == "passed" for m in ms)
        if settling or any(
                m.status == "passed" and m.check_cmd and bool(m.repo) == attached and m.checked_sha != new
                for m in ms):
            _queue_check(db, root.id, [ws.id, old, new])
        run_queued_checks(db, root.id, home)


def push_target(db: DB, m: Milestone) -> str | None:
    return db.mark(m.root_id, f"after_push:{m.id}")


def push_follows(db: DB, m: Milestone) -> list[str] | None:
    value = db.mark(m.root_id, f"push_follows:{m.id}")
    return json.loads(value) if value else None


def _same_push_scope(a: list[str] | None, b: list[str] | None) -> bool:
    if a is None or b is None:
        return a is b
    return set(a) == set(b)


def remote_head(path: str, target: str) -> str | None:
    """The exact advertised ref, empty if absent, None if the remote couldn't be read."""
    from brindle import git

    if target.isdecimal():
        remote, ref = "origin", f"refs/pull/{target}/head"
    else:
        remote, branch = target.split("/", 1)
        ref = f"refs/heads/{branch}"
    result = git.background(["ls-remote", "--refs", "--", remote, ref], path, git.QUICK_FETCH_SECONDS)
    if result is None or result.returncode:
        return None
    if not result.stdout.strip():
        return ""
    sha, _, advertised = result.stdout.strip().partition("\t")
    return sha if advertised == ref and re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", sha) else None


def _push_pending(db: DB, m: Milestone, why: str) -> None:
    changed = db.conn.execute("UPDATE milestones SET status='pending', state=NULL, state_why=?, output=?, "
                              "checked_at=NULL, checked_sha=NULL WHERE id=?", (why, why, m.id))
    if changed.rowcount:
        db.conn.execute("UPDATE autopilot SET state='running' WHERE root_id=? AND state='done'", (m.root_id,))


def ready_to_publish(db: DB, m: Milestone) -> bool:
    """A confirmed pass, a remote check waiting for its enabling push, or one the session's next push adds
    commits to: red or running CI must not hold the push that would correct it."""
    if m.status == "passed":
        return True
    target = push_target(db, m)
    if not target:
        return False
    waiting = m.status == "pending" and (
        not m.state_why or m.state_why == "waiting for push" or m.state_why.startswith("waiting for push of "))
    return waiting or _unpushed_to(db, m, target)


def _unpushed_to(db: DB, m: Milestone, target: str) -> bool:
    """Whether pushing the session's branch would add commits to ``target``: that branch on origin, or the
    open PR brindle has for it."""
    from brindle import git

    root = db.get_agent(m.root_id)
    ws = db.get_workspace(root.workspace_id) if root else None
    if ws is None or m.repo:
        return False   # an attached repo's target isn't the session's branch
    if target != f"origin/{ws.branch}":
        pr = db.conn.execute("SELECT url FROM session_prs LEFT JOIN session_pr_heads USING (root_id, branch) "
                             "WHERE root_id=? AND branch=? AND merged_at IS NULL "
                             "AND (head_ref IS NULL OR head_ref=branch)", (m.root_id, ws.branch)).fetchone()
        if not pr or not (pr[0] or "").endswith(f"/pull/{target}"):
            return False
    try:
        return git.out(["rev-list", "--count", f"refs/remotes/origin/{ws.branch}..refs/heads/{ws.branch}"],
                       ws.path) != "0"
    except (git.GitError, OSError):
        return False


def _push_snapshot(value: str | None) -> tuple[list, str | None, str | None]:
    parts, baseline, *saved = json.loads(value) if value else ([], None)
    if isinstance(parts, str):  # goals armed by an earlier version
        parts = [[f"{parts}^1", parts]]
    parts = parts or []
    # Older snapshots recorded only the final landing's baseline.
    for index, part in enumerate(parts):
        if len(part) < 5:
            source = part[2] if len(part) == 3 else None
            parts[index] = [*part[:2], source, baseline if index == len(parts) - 1 else None, 0]
    goal_baseline = (saved[0] if saved else None) if parts else baseline
    return parts, baseline, goal_baseline


def _encode_push_snapshot(parts: list, goal_baseline: str | None) -> str:
    if not parts:
        return json.dumps([[], goal_baseline])
    # Keep the goal-time head available if all tentative landings are rolled back.
    snapshot = [parts, parts[-1][3]]
    if goal_baseline is not None:
        snapshot.append(goal_baseline)
    return json.dumps(snapshot)


def _ordered_push_parts(parts: Iterable[list]) -> list:
    kept = {}
    for part in sorted(parts, key=lambda p: p[4]):
        # The same landing may have armed several overlapping rows. A copy
        # may also have learned its missing baseline on a later observation.
        key = json.dumps(part[:3], sort_keys=True)
        first = kept.setdefault(key, part)
        if first[3] is None and part[3] is not None:
            kept[key] = [*first[:3], part[3], *first[4:]]
    return list(kept.values())


def wait_for_push(db: DB, m: Milestone, target: str, sha: str, baseline: str | None, *,
                  parent: str | None = None, source: str | None = None, branch: str | None = None) -> int | None:
    key = f"push_snapshot:{m.id}"
    with (nullcontext(db.conn) if db.conn.in_transaction else db.tx()) as c:
        parts, _, goal_baseline = _push_snapshot(db.mark(m.root_id, key))
        part = [parent or f"{sha}^1", sha, source or m.title]
        order = None
        if not any(old[:3] == part for old in parts):
            # Allocate across all rows under the goal transaction so distinct
            # scopes can later be combined in the order their landings occurred.
            order, = c.execute("SELECT COALESCE(MAX(json_extract(value, '$[0][#-1][4]')), 0) + 1 "
                               "FROM agent_marks WHERE agent_id=? AND kind GLOB 'push_snapshot:*'",
                               (m.root_id,)).fetchone()
            parts.append([*part, baseline, order, branch])
        snapshot = _encode_push_snapshot(parts, goal_baseline)
        c.execute("INSERT OR REPLACE INTO agent_marks(agent_id, kind, value) VALUES(?,?,?)",
                  (m.root_id, key, snapshot))
        _push_pending(db, m, f"waiting for push of {sha} to {target}")
        return order


def remove_push_parts(db: DB, root_id: str, parent: str, worker: str, source: str, orders: set[int],
                      prior_verdicts: list[tuple[Milestone, str]]) -> None:
    """Remove this merge's additions even if a goal edit carried them to new rows."""
    with db.tx() as c:
        for m, target in prior_verdicts:
            why = f"waiting for push of {worker} to {target}"
            c.execute("UPDATE milestones SET status=?, output=?, checked_sha=?, checked_at=?, state=?, state_why=? "
                      "WHERE id=? AND status='pending' AND checked_at IS NULL AND checked_sha IS NULL "
                      "AND state IS NULL AND state_why=? AND output=?",
                      (m.status, m.output, m.checked_sha, m.checked_at, m.state, m.state_why, m.id, why, why))
        snapshots = c.execute("SELECT kind, value FROM agent_marks WHERE agent_id=? AND kind GLOB 'push_snapshot:*'",
                              (root_id,)).fetchall()
        for key, snapshot in snapshots:
            parts, _, goal_baseline = _push_snapshot(snapshot)
            kept = [part for part in parts if part[4] not in orders or part[:3] != [parent, worker, source]]
            if len(kept) == len(parts):
                continue
            if kept or goal_baseline is not None:
                c.execute("UPDATE agent_marks SET value=? WHERE agent_id=? AND kind=?",
                          (_encode_push_snapshot(kept, goal_baseline), root_id, key))
            else:
                c.execute("DELETE FROM agent_marks WHERE agent_id=? AND kind=?", (root_id, key))


def _checks_pushed_head(db: DB, root_id: str, position: int | None) -> bool:
    return any(push_target(db, m) for m in db.milestones(root_id) if position is None or position == m.position)


def _touched(path: str, parent: str, merged: str) -> set[str]:
    from brindle import git

    names = git.out_once(["diff", "--name-only", "--no-renames", "-z", parent, merged], path, raw=True)
    return {name for name in names.split("\0") if name}


def _held(path: str, parent: str, merged: str, tip: str, touched: set[str]) -> bool:
    """Whether ``tip``'s history ever held the landing: its commit, or (when
    rebased, squashed or cherry-picked) a commit with its change."""
    from brindle import git

    if git.is_ancestor(path, merged, tip):
        return True
    commits = git.out_once(["rev-list", "--full-history", tip, f"^{parent}", "--", *sorted(touched)], path)
    for commit in commits.splitlines():
        held = git.run(["merge-tree", "--write-tree", f"--merge-base={parent}", commit, merged], path, check=False)
        if held.returncode not in (0, 1):
            raise git.GitError(f"couldn't compare {commit} with the landing {merged}")
        if not held.returncode and held.stdout.strip() == git.out_once(["rev-parse", f"{commit}^{{tree}}"], path):
            return True
    return False


def _entry(path: str, commit: str, name: str) -> list[str] | None:
    """``[mode, object]`` of file ``name`` in ``commit``, or None where it isn't."""
    from brindle import git

    line = git.out_once(["--literal-pathspecs", "ls-tree", "-z", commit, "--", name], path, raw=True)
    return line.split("\t", 1)[0].split()[::2] if line else None


def _renames(path: str, old: str, new: str) -> dict[str, str]:
    """``{name in old: name in new}`` of the files git reads as renamed from ``old`` to ``new``."""
    from brindle import git

    fields = git.out_once(["diff-tree", "-r", "-M", "--diff-filter=R", "--name-status", "-z", old, new],
                          path, raw=True).split("\0")
    return dict(zip(fields[1::3], fields[2::3]))


def _lines(path: str, commit: str, name: str) -> list[str]:
    from brindle import git

    return git.out_once(["cat-file", "blob", f"{commit}:{name}"], path, raw=True).split("\n")


def _grep(path: str, commit: str, show: list[str], texts: list[str]) -> str:
    """``git grep`` of ``commit``'s text files for any of ``texts``. Only what matches is read, so other files
    needn't even be UTF-8."""
    from brindle import git

    # The output is read here, so none of the person's own grep settings may decorate or widen it.
    plain = ["--no-color", "--no-line-number", "--no-column", "--no-recurse-submodules"]
    search = git.run(["grep", *plain, *show, "-I", "-F", "-f", "-", commit, "--"], path, check=False,
                     input="".join(f"{text}\n" for text in texts))
    if search.returncode not in (0, 1):
        raise git.GitError(f"couldn't search {commit}")
    return search.stdout


def _added(path: str, merged: str, ours: str, blocks: list[list[str]]) -> list[tuple[str, int, int]]:
    """Where ``ours`` has the lines of one of ``blocks`` together among what it added since ``merged``, indented
    any way, each as ``(name, start, end)``."""
    changed = _touched(path, merged, ours)
    before = {new: old for old, new in _renames(path, merged, ours).items()}
    found = []
    holding = _grep(path, ours, ["-z", "-l"], [max(block, key=len) for block in blocks])
    for name in (entry.split(":", 1)[1] for entry in holding.split("\0") if entry):
        if name in changed:
            there = [line.strip() for line in _lines(path, ours, name)]
            for _, _, at, length in _hunks(path, merged, ours, before.get(name, name), name) or []:
                found += [(name, i, i + len(block)) for block in blocks
                          for i in range(at, at + length - len(block) + 1) if there[i:i + len(block)] == block]
    return found


def _moved(path: str, parent: str, merged: str, ours: str, lines: list[str]) -> list[tuple[str, int, int]]:
    """Where ``ours`` put ``lines`` of the landing ``parent``..``merged`` that it removed: all together, else
    (moved and edited) wherever it added one of them that ``parent`` had nowhere, so unrelated code with a
    common line isn't taken for it. Lines without a letter or digit can't be told apart at all."""
    wanted = [line.strip() for line in lines]
    telling = [line for line in dict.fromkeys(wanted) if any(c.isalnum() for c in line)]
    if not telling:
        return []
    if found := _added(path, merged, ours, [wanted]):
        return found
    old = {line.strip() for line in _grep(path, parent, ["-h"], telling).split("\n")}
    alone = [[line] for line in telling if line not in old]
    return _added(path, merged, ours, alone) if alone else []


def _restored(path: str, parent: str, ours: str, name: str, here: str, at: int, length: int) -> bool:
    """Whether ``ours`` (where ``name`` is ``here``) has any of the ``length`` lines at ``at`` that ``parent``
    had and a landing replaced: they were put back."""
    hunks = _hunks(path, parent, ours, name, here) or []
    return sum(max(0, min(start + removed, at + length) - max(start, at)) for start, removed, _, _ in hunks) < length


def _hunks(path: str, old: str, new: str, name: str,
           renamed: str | None = None) -> list[tuple[int, int, int, int]] | None:
    """The changes to ``name`` from ``old`` to ``new`` (where it is called ``renamed``), each as 0-based
    ``(start, length)`` in ``old`` then in ``new``; None where git can't give them by line (a binary file)."""
    from brindle import git

    names = [name] if renamed in (None, name) else [name, renamed]
    diff = git.out_once(["--literal-pathspecs", "diff-tree", "-r", "-p", "--unified=0",
                         "--no-renames" if len(names) == 1 else "-M",
                         "--no-ext-diff", "--no-textconv", old, new, "--", *names], path, raw=True)
    if "\nBinary files " in diff:
        return None
    hunks = []
    for found in re.findall(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@", diff, re.M):
        start, length, new_start, new_length = (int(n or 1) for n in found)
        # A side with no lines names the line before the point; else it names its first line.
        hunks.append((start - bool(length), length, new_start - bool(new_length), new_length))
    return hunks


def _touches(at: int, length: int, start: int, end: int) -> bool:
    """Whether a change to the ``length`` lines at ``at`` reaches lines ``start``:``end``. Lines added beside a
    range aren't part of it; an empty range (its lines were removed) is reached by any change at that point."""
    if start == end:
        return at <= start <= at + length
    if not length:
        return start < at < end
    return at < end and at + length > start


def _follow(hunks: list, start: int, end: int) -> tuple[int, int]:
    """Where lines ``start``:``end`` of a diff's old side are on its new side, with whatever replaced them."""
    reached = [h for h in hunks if _touches(h[0], h[1], start, end)]
    shift = sum(h[3] - h[1] for h in hunks if h not in reached and h[0] + h[1] <= start)
    new_start = start + shift
    new_end = end + shift + sum(h[3] - h[1] for h in reached)
    if reached and reached[0][0] <= start:
        new_start = reached[0][2]
    if reached and reached[-1][0] + reached[-1][1] >= end:
        new_end = reached[-1][2] + reached[-1][3]
    return new_start, new_end


def _same_lines(path: str, parent: str, merged: str, ours: str, theirs: str, names: list[str]) -> bool:
    """Whether commit ``theirs`` has what commit ``ours`` has on the lines the landing ``parent``..``merged``
    changed in ``names``, wherever they have moved (a renamed file, a block moved within it or to another) and
    whatever has replaced them since."""
    renamed = _renames(path, merged, ours)
    for name in names:
        here = renamed.get(name, name)
        before, after = _entry(path, parent, name), _entry(path, merged, name)
        if here == name and _entry(path, ours, name) == after == _entry(path, theirs, name):
            continue
        changed: list | None = []
        since: list | None = []
        if after is not None:   # else the landing removed the file, which is compared whole
            changed, since = _hunks(path, parent, merged, name), _hunks(path, merged, ours, name, here)
        places: dict[str, list[tuple[int, int]]] = {here: []}
        for old_at, old_length, at, length in (changed or []) if since is not None else []:
            places[here].append(_follow(since, at, at + length))
            for start, removed, _, added in since:
                first, last = max(at, start), min(at + length, start + removed)
                # Removed outright, or what was there before put back: look where they went. Lines changed
                # to something new are compared where they are.
                if first < last and (not added or _restored(path, parent, ours, name, here, old_at, old_length)):
                    for moved, *found in _moved(path, parent, merged, ours, _lines(path, merged, name)[first:last]):
                        places.setdefault(moved, []).append(tuple(found))
        for place, ranges in places.items():
            there_name = place
            if _entry(path, theirs, place) is None:   # renamed since, by the session or the target
                there_name = _renames(path, ours, theirs).get(place, place)
            held, there = _entry(path, ours, place), _entry(path, theirs, there_name)
            if held == there:
                continue
            if held is None or there is None or after is None or changed is None or since is None:
                return False
            if place == here and (before is None or before[0] != after[0]) and held[0] != there[0]:
                return False   # the landing set the file's mode
            differs = _hunks(path, ours, theirs, place, there_name)
            if differs is None or any(_touches(h[0], h[1], start, end) for h in differs for start, end in ranges):
                return False
    return True


def _push_contains_merges(path: str, target: str, pushed: str, parts: list, session: str) -> bool | str | None:
    """True when ``pushed`` delivers every landing: on the lines each one changed it has what the session's
    commit ``session`` has, so a fix kept, improved or undone there counts once that is pushed. False when one
    isn't pushed yet: also while ``pushed`` is still the head the target had when it landed, without it, however
    the lines read. The names of the fixes, when they were pushed but ``pushed`` has lines the session never
    had (edited on the target's branch). None when it can't be told. A checkout switched to a branch that never
    held a landing isn't the session for it: the branch it landed on is read instead."""
    from brindle import git

    remote = "origin" if target.isdecimal() else target.split("/", 1)[0]
    edited = []
    try:
        if not git.background_fetch(path, ["--no-tags", "--", remote, pushed], git.QUICK_FETCH_SECONDS):
            return None
        head = git.out(["rev-parse", "--verify", f"{session}^{{commit}}"], path)
        for parent, merged, *rest in parts:
            touched = set(_touched(path, parent, merged))
            if len(rest) > 1 and rest[1] == pushed and not _held(path, parent, merged, pushed, touched):
                return False   # nothing was pushed since it landed
            names = sorted(touched)
            ours = head
            branch = rest[3] if len(rest) > 3 else None   # [source, baseline, order, branch]
            if branch and not _held(path, parent, merged, head, touched):
                found = git.run(["rev-parse", "--verify", "--quiet", f"refs/heads/{branch}^{{commit}}"],
                                path, check=False)
                ours = found.stdout.strip() or merged   # that branch is gone: the fix as it landed
            if _same_lines(path, parent, merged, ours, pushed, names):
                continue
            if not _held(path, parent, merged, pushed, touched):
                return False
            # The push may only be behind: it then has these lines as the session once did.
            renamed = _renames(path, merged, ours)
            later = git.out_once(["rev-list", ours, f"^{parent}", "--", *names,
                                  *(renamed[name] for name in names if name in renamed)], path).splitlines()
            if any(_same_lines(path, parent, merged, version, pushed, names) for version in [merged, *later]):
                return False
            edited.append(rest[0] if rest else merged[:12])
        return ", ".join(dict.fromkeys(edited)) or True
    except (git.GitError, OSError):
        return None


def _verify_push(db: DB, m: Milestone, checkout: Workspace, cfg: RepoConfig,
                 target: str) -> tuple[bool, bool]:
    """Return (new pass, new regression). An inconclusive observation leaves the row pending."""
    from brindle import git, github_checks, milestone_gate, workspaces

    key = f"push_snapshot:{m.id}"
    # A landing records its part before Git merges it, under this lock: read both under it, so every part
    # read here is on the session branch read here.
    with milestone_gate.landing_owner_lock(m.root_id):
        snapshot = db.mark(m.root_id, key)
        try:
            session = git.out(["rev-parse", "--verify", f"refs/heads/{checkout.branch}"], checkout.path)
        except git.GitError:
            session = ""   # can't be told
    parts, baseline, goal_baseline = _push_snapshot(snapshot)
    pushed = remote_head(checkout.path, target)
    contains = False
    if any(isinstance(part[1], dict) for part in parts):
        contains = None  # Older unresolved snapshots cannot prove a landing.
    else:
        if baseline is None and pushed is not None:
            # The first observation establishes a baseline.
            for part in parts:
                part[3] = part[3] or pushed
            observed = _encode_push_snapshot(parts, goal_baseline if parts else pushed)
            if not db.swap_mark(m.root_id, key, snapshot, observed):
                return False, False
            snapshot = observed
        if pushed and parts:
            # Judged by what it holds, baseline or not: the session's own version may be there already.
            contains = _push_contains_merges(checkout.path, target, pushed, parts, session)
        elif pushed and baseline is not None:
            contains = pushed != baseline   # nothing landed to look for: only a later push qualifies
    waiting = contains is not True
    remote = "origin" if target.isdecimal() else target.split("/", 1)[0]
    gh_env = github_checks.remote_gh_env(checkout.path, remote) if not waiting else None
    env = {**workspaces.workspace_env(checkout, cfg), **(gh_env or {}), "BRINDLE_PUSHED_SHA": pushed}

    def ci_matches_push() -> bool:
        if target.isdecimal():
            return github_checks.pr_head_sha(checkout.path, target, env) == pushed
        return True

    ready = gh_env is not None and ci_matches_push()
    with db.tx():
        if db.mark(m.root_id, key) != snapshot:
            return False, False
        if pushed is None or contains is None:
            # A failed verdict still blocks its own head, or an unknown head.
            # A different advertised commit needs verification of its own.
            if db.conn.execute("SELECT 1 FROM milestones WHERE id=? AND (status='passed' OR "
                               "(status='failed' AND ? IS NOT NULL AND checked_sha IS NOT ?))",
                               (m.id, pushed, pushed)).fetchone():
                _push_pending(db, m, f"waiting for CI on {pushed}" if pushed else "waiting for remote verification")
        elif waiting:
            why = "waiting for push"
            if isinstance(contains, str):
                there = f"PR {target}" if target.isdecimal() else target
                why = (f"waiting for push of {contains}: {there} has changes to those lines that the session "
                       "doesn't. Merge that branch back into the session, then push.")
            _push_pending(db, m, why)
        elif not ready or m.checked_sha != pushed:
            _push_pending(db, m, f"waiting for CI on {pushed}")
    if not ready:
        return False, False

    ok, out, completed = (github_checks.brindle_check(checkout.path, m.check_cmd, target, pushed, env)
                          or run_check(m.check_cmd, checkout.path, env, cfg.check_timeout,
                                       full_output=True, with_status=True))

    def head_still_matches() -> bool:
        return remote_head(checkout.path, target) == pushed and ci_matches_push()

    prefix = f"$ {m.check_cmd}\n"
    report = out.removeprefix(prefix)
    pending = (report.rstrip().endswith("(exit 8)") or "\tpending\t" in report
               or "no checks reported on the " in report)
    confirmed = False
    if completed and not pending and head_still_matches():
        commit_state = github_checks.commit_ci_state(checkout.path, pushed, env)
        confirmed = commit_state == ("success" if ok else "failure") and head_still_matches()
    if ok and confirmed:
        # A commit made while CI was read is one this pass never looked at.
        try:
            confirmed = git.out(["rev-parse", "--verify", f"refs/heads/{checkout.branch}"], checkout.path) == session
        except git.GitError:
            confirmed = False
    out = prefix + tail(report) if out.startswith(prefix) else tail(out)
    with db.tx() as c:
        if db.mark(m.root_id, key) != snapshot:
            return False, False
        if not confirmed:
            _push_pending(db, m, f"waiting for CI on {pushed}" if completed else out)
            return False, False
        state, why = check_state(ok, out, bool(m.ever_passed))
        db.record_check(m.id, ok, out, pushed, state=state, state_why=why)
        failure_key = f"push_failure:{m.id}"
        regression = not ok and bool(m.passed_sha) and db.mark(m.root_id, failure_key) != pushed
        if ok:
            c.execute("DELETE FROM agent_marks WHERE agent_id=? AND kind=?", (m.root_id, failure_key))
        else:
            c.execute("INSERT OR REPLACE INTO agent_marks(agent_id, kind, value) VALUES(?,?,?)",
                      (m.root_id, failure_key, pushed))
    if regression:
        escapes.milestone_regressed(db, checkout.repo_root, checkout.path, m.title, m.passed_sha, pushed)
    return ok and m.passed_sha != pushed, regression


def check_in_background(db: DB, root_id: str, ws: Workspace, position: int | None,
                        detach=None, queue: bool = False) -> str:
    """Start the milestone checks detached and return at once. The result is
    delivered to the session root's inbox (see cli._check_milestones). A full
    suite can outrun an MCP call's time limit, and nothing should wait on it.
    ``detach`` starts the helper's argv (the daemon passes one that also
    reports when it exits). With ``queue`` (a merge that completed a
    milestone, ``brindle.milestone_gate``), a check already running doesn't
    drop this one: it starts once that one finishes (``run_queued_checks``).
    One check runs per session at a time: starting one claims the session
    atomically (``_claim``), so of two callers that both found it idle, one
    starts and the other is told (or queued)."""
    ap = db.get_autopilot(root_id)
    if ap and ap.state == "done" and not _checks_pushed_head(db, root_id, position):
        return progress(db, root_id, in_flight=False)
    if ap is None:
        return _start_check(db, root_id, ws, position, detach, None, automatic=queue)
    if (claim := _claim(db, root_id)) is not None:
        return _start_check(db, root_id, ws, position, detach, claim, automatic=queue)
    if not queue:
        return ("A milestone check is already running; its result arrives as a message. "
                "Carry on with other work meanwhile.")
    _queue_check(db, root_id, position)
    if (claim := _claim(db, root_id)) is not None:   # the run under way finished (and drained) meanwhile
        return _start_queued(db, root_id, ws, detach, claim) or "Its check is starting."
    return "Its check starts once the milestone check under way finishes; the result arrives as a message."


_clock = time.time   # the claim's clock (a test's fake one)


def _claim(db: DB, root_id: str) -> float | None:
    """Mark session ``root_id`` checking unless a check is already under way
    (``checking``), in one write: of two callers, one wins. Returns the
    claim (the ``checking_since`` written), which its helper gives back
    with ``release_check``; None when another check holds the session. A
    claim older than CHECKING_TIMEOUT counts as abandoned and is taken over."""
    now = _clock()
    with db.tx() as c:
        won = c.execute(
            "UPDATE autopilot SET checking_since=? WHERE root_id=? "
            "AND (checking_since IS NULL OR checking_since=0 OR checking_since<=?)",
            (now, root_id, now - CHECKING_TIMEOUT)).rowcount == 1
    if not won:
        return None
    bus.publish_agent(db, "autopilot.checking", root_id, checking=True)
    return now


def release_check(db: DB, root_id: str, claim: float | None) -> bool:
    """Give back claim ``claim`` (None: a helper started without one, which
    clears the mark as before). False, changing nothing, when the claim was
    taken over meanwhile: the session is the newer check's, which releases
    it and drains the queue itself."""
    if claim is None:
        set_checking(db, root_id, False)
        return True
    with db.tx() as c:
        mine = c.execute("UPDATE autopilot SET checking_since=NULL WHERE root_id=? AND checking_since=?",
                         (root_id, claim)).rowcount == 1
    if mine:
        bus.publish_agent(db, "autopilot.checking", root_id, checking=False)
    return mine


def _start_check(db: DB, root_id: str, ws: Workspace, position: int | None, detach,
                 claim: float | None, *, merge: list[str] | None = None, automatic: bool = False) -> str:
    """Start the detached check, holding the session's claim ``claim``."""
    from brindle.providers import brindle_invocation

    args = [*brindle_invocation(), "_check-milestones", root_id, ws.id]
    if position is not None:
        args += ["--position", str(position)]
    if merge is not None:
        args += ["--merge-diff", json.dumps(merge)]
    if automatic:
        args.append("--automatic")
    if claim is not None:
        args += ["--claim", repr(claim)]
    try:
        (detach or _detach)(args)
    except Exception:
        if claim is not None:
            release_check(db, root_id, claim)
        raise
    which = "milestones affected by the merge" if merge else f"milestone {position}" if position else "every milestone"
    return (f"Checking {which} in the background (the checks run in your checkout; results "
            "already recorded for this commit are reused). The result arrives as a message; "
            "carry on with other work meanwhile, and don't claim a milestone done until it does.")


def settle_checked(db: DB, root_id: str, cfg: RepoConfig, head: str | None, *, newly_passed: bool,
                   position: int | None = None, regressed: list[Milestone] | None = None,
                   done: bool | None = None) -> tuple[list[Milestone], bool, str | None, Autopilot | None]:
    """After milestone results were recorded (by ``check_milestones``, or by
    the merge gate, ``brindle.milestone_gate``): count progress, move the
    goal to done, auditing or running, queue a landing, tell the app and
    sync the goals file. ``head`` is the checked checkout's commit (None:
    dirty); ``done=False`` holds the goal open. Returns the
    milestones, whether the goal is done, the AUDIT_HOLD key that applies
    (None: reached) and the autopilot row."""
    if newly_passed:
        db.bump_progress(root_id)
    with db.tx():
        ms = db.milestones(root_id)
        ap = db.get_autopilot(root_id)
        publishable = (done is not False and not (ap and ap.state == "blocked")
                       and bool(ms) and all(ready_to_publish(db, m) for m in ms))
        done = publishable and all(m.status == "passed" for m in ms)
        audit = audit_due(ap, cfg, head) if publishable and ap else None
        if done and audit is None:
            db.update_autopilot(root_id, state="done", note=None)
        elif audit == "start":
            db.update_autopilot(root_id, state="auditing")
        elif done or (ap and ap.state in ("done", "auditing")):
            db.update_autopilot(root_id, state="running")
    phase_landing(db, root_id, newly_passed=newly_passed)
    bus.publish_agent(db, "autopilot.checked", root_id, position=position,
                      passed=sum(m.status == "passed" for m in ms), total=len(ms),
                      regressed=[m.position for m in regressed or []], done=done)
    sync_goals_file(db, root_id)
    return ms, done, audit, ap


def _queue_check(db: DB, root_id: str, item: int | list[str] | None) -> None:
    with db.tx() as c:
        row = c.execute("SELECT value FROM agent_marks WHERE agent_id=? AND kind=?",
                        (root_id, CHECK_QUEUED)).fetchone()
        queued = json.loads(row["value"]) if row else []
        if item not in queued:
            queued.append(item)
        c.execute("INSERT INTO agent_marks (agent_id, kind, value) VALUES (?,?,?) "
                  "ON CONFLICT(agent_id, kind) DO UPDATE SET value=excluded.value",
                  (root_id, CHECK_QUEUED, json.dumps(queued)))


def _pop_queued(db: DB, root_id: str) -> tuple[bool, int | list[str] | None]:
    """Take the first runnable check, leaving dirty merge checkouts queued."""
    queued = json.loads(db.mark(root_id, CHECK_QUEUED) or "[]")
    for item in queued:
        if isinstance(item, list) and (checkout := db.get_workspace(item[0])) is not None:
            if _commit(checkout, tracked_only=True) is None:
                continue
        break
    else:
        return False, None
    with db.tx() as c:
        queued = json.loads(db.mark(root_id, CHECK_QUEUED) or "[]")
        if item not in queued:
            return False, None
        queued.remove(item)
        if queued:
            c.execute("UPDATE agent_marks SET value=? WHERE agent_id=? AND kind=?",
                      (json.dumps(queued), root_id, CHECK_QUEUED))
        else:
            c.execute("DELETE FROM agent_marks WHERE agent_id=? AND kind=?", (root_id, CHECK_QUEUED))
    return True, item


def run_queued_checks(db: DB, root_id: str, ws: Workspace, detach=None) -> str | None:
    """Start the next milestone check queued while another ran
    (``check_in_background``'s ``queue``), for exactly the milestone it was
    queued for; the rest stay queued for when it finishes. None when nothing
    was queued. Called when a check finishes, after it gave up its claim."""
    if db.mark(root_id, CHECK_QUEUED) and (claim := _claim(db, root_id)) is not None:
        return _start_queued(db, root_id, ws, detach, claim)
    return None


def _start_queued(db: DB, root_id: str, ws: Workspace, detach, claim: float) -> str | None:
    """``run_queued_checks`` holding the session's claim ``claim``: given back when nothing is queued."""
    while True:
        found, item = _pop_queued(db, root_id)
        if not found:
            release_check(db, root_id, claim)
            return None
        if isinstance(item, list):
            try:
                return _start_check(db, root_id, ws, None, detach, claim, merge=item)
            except Exception:
                _queue_check(db, root_id, item)
                raise
        ap = db.get_autopilot(root_id)
        if ap is None or ap.state != "done" or _checks_pushed_head(db, root_id, item):
            return _start_check(db, root_id, ws, item, detach, claim, automatic=True)


_CHECK_OUTPUT = "\nMilestone {m.position} check output:\n{m.output}"


def check_milestones(db: DB, root_id: str, ws: Workspace, position: int | None = None,
                     cfg: RepoConfig | None = None, *, merge: list[str] | None = None,
                     pre_pr_sha: str | None = None, historical_pin: bool = False, automatic: bool = False) -> str:
    """Record checks for a request, the milestones a merge touched, or the final PR."""
    from brindle import gates, git, repos, workspaces

    pre_pr = pre_pr_sha is not None
    # Local checks leave completed goals alone. Remote CI can move independently.
    ap = db.get_autopilot(root_id)
    if ap and ap.state == "done" and merge is None and not pre_pr and not _checks_pushed_head(db, root_id, position):
        return progress(db, root_id, in_flight=False)
    cfg = cfg or workspace_config(ws, session=True)
    ms = db.milestones(root_id)
    if not ms:
        raise AutopilotError("no milestones yet: record the goal with set_goal first")
    chosen = [m for m in ms if position is None or m.position == position]
    if not chosen:
        raise AutopilotError(f"no milestone {position}; they're numbered 1-{len(ms)}")
    previous_failures = {(m.id, sha) for m in ms if (sha := db.mark(root_id, f"push_failure:{m.id}"))}

    def commit_of(checkout: Workspace) -> str | None:
        if pre_pr or merge is not None:
            return _commit(checkout, tracked_only=True)
        return _commit(checkout)

    head = commit_of(ws)
    if pre_pr and head != pre_pr_sha:
        raise workspaces.WorkspaceError("the session checkout must be clean and at the commit being published")
    # A milestone for a repo attached to the session runs in that repo's own
    # checkout, with that repo's config; its sha bookkeeping is that checkout's.
    sites: dict[str | None, tuple[Workspace, RepoConfig, str | None]] = {None: (ws, cfg, head)}

    def site(alias: str | None) -> tuple[Workspace, RepoConfig, str | None] | str:
        if alias not in sites:
            found = repos.resolve_attached(db, root_id, alias)
            if found is None:
                return f"repo {alias!r} isn't attached to this session (`brindle repo ls`)"
            other = repos.target_workspace(db, root_id, found.repo_root)
            sites[alias] = (other, load_repo_config(other.repo_root), commit_of(other))
        return sites[alias]

    deferred = set(json.loads(db.mark(root_id, RECHECK_DEFERRED) or "[]")) & {m.id for m in ms}
    if merge is not None:
        merged_id, old, new = merge
        merged = db.get_workspace(merged_id)
        if cfg.recheck != "touched" or merged is None:
            return progress(db, root_id, in_flight=False)
        merged_head = head if merged_id == ws.id else commit_of(merged)
        if merged_head is None:
            _queue_check(db, root_id, merge)
            return progress(db, root_id, in_flight=False)
        candidates = []
        for m in ms:
            if m.status != "passed" or not m.check_cmd or m.id in deferred or push_target(db, m):
                continue
            try:
                at = site(m.repo)
            except (git.GitError, workspaces.WorkspaceError):
                continue
            if not isinstance(at, str) and at[0].id == merged_id and m.checked_sha != merged_head:
                candidates.append(m)
        chosen = []
        if candidates:
            from brindle import check_scope

            files = git.paths(["diff", "--name-only", "--no-renames", old, new], merged.path)
            affected = check_scope.affected_checks(merged, old, files, [m.check_cmd for m in candidates])
            if commit_of(merged) != merged_head:
                _queue_check(db, root_id, merge)
                return progress(db, root_id, in_flight=False)
            touched = [m for m in candidates if m.check_cmd in affected]
            chosen = touched[:MERGE_RECHECK_LIMIT]
            deferred.update(m.id for m in touched[MERGE_RECHECK_LIMIT:])
        if not chosen and (ap is None or ap.state != "running" or any(m.status != "passed" for m in ms)):
            return progress(db, root_id, in_flight=False)

    newly_passed = False
    was_passed = {m.id for m in chosen if m.status == "passed"} if merge is not None or pre_pr else set()
    ran_ids: set[int] = set()
    opts = {"full": True} if pre_pr else {}
    interrupted = False
    final_results = []

    def record(m: Milestone, checkout: Workspace, sha: str | None, ok: bool, out: str,
               state: str, why: str | None, completed: bool) -> None:
        nonlocal newly_passed
        ran_ids.add(m.id)
        # A flaky check flipping back at the same commit doesn't count as progress.
        newly_passed |= ok and m.status != "passed" and (sha is None or m.passed_sha != sha)
        if completed and not ok and m.status == "passed" and sha and m.checked_sha:
            escapes.milestone_regressed(db, checkout.repo_root, checkout.path, m.title, m.checked_sha, sha)
        db.record_check(m.id, ok, out, sha, state=state, state_why=why)

    def run(batch: list[Milestone]) -> None:
        nonlocal interrupted, newly_passed

        for m in batch:
            if not m.check_cmd:
                continue
            # A goal edit replaces rows and removes their marks together. A
            # missing row must never turn its remote check into a local one.
            row = db.conn.execute(
                "SELECT a.value FROM milestones m LEFT JOIN agent_marks a "
                "ON a.agent_id=m.root_id AND a.kind=? WHERE m.id=? AND m.root_id=?",
                (f"after_push:{m.id}", m.id, root_id)).fetchone()
            if row is None:
                continue
            target = row[0]
            if target and pre_pr:
                continue   # Publishing the local code is what enables this check.
            if target and (automatic or merge is not None):
                # The configured check and gh probes can open the OS keychain.
                with db.tx():
                    if db.conn.execute("SELECT 1 FROM milestones WHERE id=? AND status='passed'", (m.id,)).fetchone():
                        _push_pending(db, m, "waiting for an explicit CI check")
                was_passed.discard(m.id)
                continue
            try:
                at = site(m.repo)
            except Exception as e:   # e.g. the attached repo's checkout is gone
                if target:
                    with db.tx():
                        _push_pending(db, m, "waiting for push (checkout unavailable)")
                    continue
                if pre_pr:
                    raise workspaces.WorkspaceError(f"milestone {m.position}'s checkout is unavailable: {e}") from e
                db.record_check(m.id, False, f"$ @{m.repo}: {m.check_cmd}\n(checkout unavailable: {e})", None,
                                state="failed", state_why="checkout missing")
                continue
            if isinstance(at, str):
                if target:
                    with db.tx():
                        _push_pending(db, m, "waiting for push (repo unavailable)")
                    continue
                if pre_pr:
                    raise workspaces.WorkspaceError(at)
                db.record_check(m.id, False, f"$ @{m.repo}: {m.check_cmd}\n{at}", None,
                                state="failed", state_why="repo isn't attached")
                continue
            checkout, repo_cfg, sha = at
            if target:
                passed, regression = _verify_push(db, m, checkout, repo_cfg, target)
                newly_passed |= passed
                ran_ids.add(m.id)
                was_passed.discard(m.id)
                if regression:
                    was_passed.add(m.id)
                continue
            if pre_pr and (sha is None or commit_of(checkout) != sha):
                raise workspaces.WorkspaceError(f"{checkout.branch} must be at a clean commit for the final milestone checks")
            if merge is not None and (sha != merged_head or commit_of(checkout) != sha):
                interrupted = True
                break
            # Clean passing results are cached by tree, including merge gate results.
            completed = True
            try:
                ok, out = gates.run_checked(db, checkout, m.check_cmd, workspaces.workspace_env(checkout, repo_cfg),
                                            repo_cfg.check_timeout, kind="milestone", session_id=root_id, **opts)
                state, why = check_state(ok, out, m.status == "passed" or bool(m.passed_sha or m.ever_passed))
            except Exception as e:
                completed = False
                ok, out = False, f"$ {m.check_cmd}\n(crashed: {e})"
                state, why = "failed", f"crashed: {e}"
            if merge is not None and commit_of(checkout) != sha:
                # A later merge or an edit can change the checkout during the check.
                interrupted = True
                break
            if pre_pr:
                final_results.append((m, checkout, sha, ok, out, state, why, completed))
            else:
                record(m, checkout, sha, ok, out, state, why, completed)

    run(chosen)
    if merge is not None and interrupted:
        _queue_check(db, root_id, merge)
    if position is not None and cfg.recheck == "merge" and len(ms) > 1:
        def moved(m: Milestone) -> bool:
            try:
                at = site(m.repo)
            except Exception:
                return True   # run() records why the checkout can't be used
            sha = at[2] if not isinstance(at, str) else None
            return sha is None or m.checked_sha != sha

        recheck = [m for m in db.milestones(root_id) if m.position != position and m.status == "passed" and moved(m)]
        if recheck:
            was_passed.update(m.id for m in recheck)
            run(recheck)
    if not pre_pr and not interrupted and (position is not None or merge is not None):
        # A local check can finish the goal. Before settling it, verify any
        # earlier remote pass whose target might have advanced independently.
        current = db.milestones(root_id)
        if all(m.status == "passed" for m in current):
            run([m for m in current if m.id not in ran_ids and push_target(db, m)])
    if pre_pr:
        if any(sha is None or commit_of(checkout) != sha for checkout, _cfg, sha in sites.values()):
            raise workspaces.WorkspaceError("a milestone checkout changed during the PR checks")
        if [m.id for m in ms] != [m.id for m in db.milestones(root_id)]:
            raise workspaces.WorkspaceError("the goal changed during the PR checks")
        if historical_pin:
            # An older publication pin has its own outcome. Live results still describe the session.
            for m, _checkout, _sha, ok, out, _state, _why, _completed in final_results:
                if not ok:
                    raise gates.ChecksFailed(m.check_cmd, out)
            return progress(db, root_id, in_flight=False)
        for result in final_results:
            record(*result)
    deferred.difference_update(ran_ids)
    if deferred or db.mark(root_id, RECHECK_DEFERRED):
        db.set_mark(root_id, RECHECK_DEFERRED, json.dumps(sorted(deferred)) if deferred else None)
    ms = db.milestones(root_id)
    regressed = [m for m in ms if m.id in was_passed and m.status == "failed"]
    if interrupted and not regressed:
        return progress(db, root_id, in_flight=False)
    failed = next((m for m in ms if m.check_cmd and not ready_to_publish(db, m)), None) if pre_pr else None
    if pre_pr and failed is None:
        return progress(db, root_id, in_flight=False)
    ms, done, audit, ap = settle_checked(db, root_id, cfg, head, newly_passed=newly_passed, position=position,
                                         regressed=regressed)
    if failed is not None:
        raise gates.ChecksFailed(failed.check_cmd, failed.output or "")
    regressed_ids = {m.id for m in regressed}
    shown = [m for m in ms if position is None or m.position == position or done or m.id in regressed_ids]
    lines = []
    if regressed:
        positions = ", ".join(str(m.position) for m in regressed)
        verb = "was passing but now fails" if len(regressed) == 1 else "were passing but now fail"
        lines.append(f"REGRESSED: milestone {positions} {verb}.")
    lines.append(progress(db, root_id, in_flight=False))
    for m in shown:
        if m.output and m.status == "failed":
            if (m.id, m.checked_sha) not in previous_failures:
                lines.append(_CHECK_OUTPUT.format(m=m))
        elif m.status == "pending" and m.state_why and push_target(db, m):
            lines.append(f"Milestone {m.position}: {m.state_why}.")
    if done and audit is None:
        lines.append("\n" + GOAL_REACHED)
    elif done:
        lines.append("\n" + AUDIT_HOLD[audit].format(note=(ap.note if ap else None) or ""))
    return "\n".join(lines)


def check_before_session_pr(db: DB, root_id: str, ws: Workspace, sha: str, *, pinned: bool = False) -> None:
    """Verify every milestone while the PR gate holds the checkout."""
    from contextlib import nullcontext
    from brindle import workspaces

    cfg = workspace_config(ws, session=True)
    if cfg.recheck != "touched" or not db.milestones(root_id):
        return
    if (claim := _claim(db, root_id)) is None:
        raise BlockingIOError("milestone checks are already running")
    try:
        checkout = workspaces.checkout_for_check(ws, sha, cfg) if pinned else nullcontext(ws)
        with checkout as verified:
            check_milestones(db, root_id, verified, cfg=cfg, pre_pr_sha=sha,
                             historical_pin=verified.path != ws.path)
    finally:
        if release_check(db, root_id, claim):
            try:
                run_queued_checks(db, root_id, ws)
            except Exception:
                log.exception("couldn't start pending milestone checks for %s", root_id)


# -- completion audit ---------------------------------------------------------
#
# Passing milestone checks don't prove the goal is done: a check can be too
# weak, or test the wrong thing. So once every milestone passes, an
# adversarial reviewer compares the work with the original goal before the
# goal counts as reached (``goal_audit`` in .brindle/config.json turns it off).

GOAL_REACHED = "Every milestone's check passes: the goal is reached. Tell the user."
AUDIT_HOLD = {
    "start": ("Every milestone's check passes. Before the goal counts as reached, an independent "
              "auditor is checking the work against the original goal; its verdict arrives as a "
              "message. Don't tell the user the goal is reached yet."),
    "gaps": ("Every milestone's check passes, but the completion audit of this commit found "
             "gaps. If a gap is an intentional scope choice, trade-off, or awaiting user decision, "
             "record it with record_audit_decision so subsequent audits respect the decision. "
             "Otherwise close them, commit, and call check_milestone again to re-audit.\n\n{note}"),
    "dirty": ("Every milestone's check passes, but your checkout has uncommitted changes, so "
              "there's no commit to audit. Commit them and call check_milestone again."),
}
MAX_AUDIT_PASSES = 2

AUDIT = """You are conducting a fast, final audit to verify: did the updates do what the milestones say they did?
{check_status} Your job is a quick delivery verification: check that the deliverables described in the milestones are genuinely implemented in the code.

The goal: {goal}{detail}

Milestones under audit:
{milestones}

{work} No check summary will arrive for this audit; don't wait for one.

Verification instructions:
- Fast single pass: Inspect the changes (using the git commands above) to confirm that the requested features, fixes, or deliverables are present.
- Trust passing checks unless a deliverable is visibly missing, stubbed out (`TODO`, `pass`, or dummy returns), or unhandled.
- Do NOT debate test assertion depth, testing style, code architecture, or aesthetic choices. If a milestone's check passes and the deliverable is implemented in the diff, consider that milestone delivered.
- Do NOT create scratch files, write temporary probe scripts, or run extensive test suites.
- Separate findings into:
  1. "Work not done" (missing implementation for deliverables).
  2. "Disclosed and awaiting owner decision" (deliberate scope choices, proposals or options awaiting user decision).
- Do not re-raise any gap or choice that earlier audits mentioned and the supervisor or owner has accepted.
{prior_decisions}
Call submit_review once and immediately.
- approved=true if the updates delivered what the milestones asked for.
- approved=false only if a concrete milestone deliverable is missing or incomplete, listing each missing item: the milestone it concerns, file:line where it applies, what is missing, and what would close it."""

RE_AUDIT = """You are conducting a fast, bounded re-audit of a finished autopilot goal.
{check_status} Prior audits identified specific gaps and recorded decisions.
DO NOT move the goalposts or introduce new requirements that were not flagged in earlier audits.
Your job is a quick delivery verification: did the latest updates resolve the previously identified gaps?

The goal: {goal}{detail}

Milestones under audit:
{milestones}

{work} No check summary will arrive for this audit; don't wait for one.

Prior audit findings and accepted decisions:
{prior_decisions}

Re-audit rules:
- Strictly bounded scope: Only verify whether the previously flagged gaps have been addressed in the diff or resolved by an accepted decision.
- Do NOT introduce new criteria, debate testing style, or re-open closed topics.
- Fast single pass: Inspect the diff, verify whether the fixes were implemented, and immediately call submit_review. Do not create scratch files or run extra test suites.
- Separate findings into:
  1. "Work not done" (missing implementation for previously flagged gaps).
  2. "Disclosed and awaiting owner decision" (deliberate scope choices, proposals or options awaiting user decision).
- If a prior gap has been addressed by code or tests, consider it closed.
- If an item was accepted as a decision or scope exclusion, do NOT flag it as a gap.
- If and only if previously flagged gaps remain unresolved without an accepted decision, report them.

Call submit_review once and immediately. approved=true if all previously identified gaps are resolved (or accepted).
Otherwise approved=false, listing only the remaining unresolved gaps: what is still missing and what would close it."""


def _commit(ws: Workspace | None, *, tracked_only: bool = False) -> str | None:
    """``ws``'s HEAD, or None when it has uncommitted changes (or isn't a checkout)."""
    from brindle import git

    if ws is None:
        return None
    try:
        return None if git.dirty_files(ws.path, tracked_only=tracked_only) else git.out(["rev-parse", "HEAD"], ws.path)
    except git.GitError:
        return None


AUDIT_GAPS_PERSON = "Found more to do"


def person_note(ap: Autopilot) -> str | None:
    """``ap.note`` as the person sees it: the auditor's report is for the
    supervisor only, so a note that is a recorded audit report (whatever the
    state or verdict it was left under) shows a plain status instead."""
    note = ap.note
    if note and note in (ap.audit_history or ""):
        return AUDIT_GAPS_PERSON
    return note


def audit_due(ap: Autopilot, cfg: RepoConfig, head: str | None) -> str | None:
    """With every milestone passing: None if the goal is reached (the audit is
    off, or approved ``head``), else which AUDIT_HOLD applies."""
    if not cfg.goal_audit:
        return None
    if head is None:
        return "dirty"
    if ap.audit_sha == head:
        if ap.audit_ok:
            return None
        if ap.audit_ok == 0:
            return "gaps"
    return "start"


def audit_prompt(db: DB, ap: Autopilot, head: str, *, publication: bool = False) -> str:
    ms = [m for m in db.milestones(ap.root_id) if m.kind != SMALL_FIX]   # small fixes have nothing to audit
    lines = [f"{m.position}. {m.title} (check: `{m.check_cmd or 'none'}`)"
             + (f"\n   {m.detail}" if m.detail else "") for m in ms]
    history_text = (getattr(ap, "audit_history", None) or ap.note or "").strip()
    template = RE_AUDIT if history_text else AUDIT
    prior = f"\nPrior audit notes / accepted decisions:\n{history_text}\n" if history_text else ""
    return template.format(
        check_status=("Audit the local deliverables for publication. After-push checks still need the pushed commit."
                      if publication else "Every milestone's check command has already passed."),
        goal=ap.goal, detail=f"\n\n{ap.detail.strip()}" if ap.detail and ap.detail.strip() else "",
        milestones="\n".join(lines), work=(
            f"The work since the goal was set: run `git log --oneline {ap.goal_sha}..{head}` and "
            f"`git diff {ap.goal_sha}..{head}` in this checkout." if ap.goal_sha else
            f"The goal's starting commit wasn't recorded: use `git log` to find where this "
            f"work began, and audit up to {head}."),
        prior_decisions=prior,
    )


def _end_audit(db: DB, root_id: str, auditor_id: str | None, ms: list[Milestone] | None = None) -> None:
    """Return a goal whose audit can't run to running, only if it is still
    auditing with the same auditor (and milestones): a block or a new audit
    recorded meanwhile stands."""
    with (nullcontext() if db.conn.in_transaction else db.tx()):
        current = db.get_autopilot(root_id)
        if (current and current.state == "auditing" and current.auditor_id == auditor_id
                and (ms is None or db.milestones(root_id) == ms)):
            db.update_autopilot(root_id, state="running", auditor_id=None)


def start_audit(db: DB, root_id: str, ws: Workspace | None, cfg: RepoConfig | None = None,
                *, from_stop: bool = False) -> Agent | None:
    """Start the completion audit of ``ws``'s HEAD: a read-only reviewer whose
    verdict ``record_audit`` takes. None if one is already running or the
    session isn't waiting on one. A stop also starts an audit whose launch
    was missed, or returns the goal to running if its auditor died."""
    from brindle import agents

    # The check helper, merge and stop can run in separate processes. The
    # claim covers spawn through publication of the auditor's ID.
    key = hashlib.sha1(root_id.encode()).hexdigest()[:16]
    with ExitStack() as launch:
        try:
            launch.enter_context(filelock.locked(brindle_home() / "locks" / f"audit-{key}.lock", blocking=False))
        except BlockingIOError:
            return None
        ap = db.get_autopilot(root_id)
        if ap is None or ap.state != "auditing":
            return None
        running = db.get_agent(ap.auditor_id) if ap.auditor_id else None
        active = (running is not None and running.result is None and running.status not in ("paused", "done")
                  and agents.alive_or_starting(running))
        if from_stop and ap.auditor_id:
            if not active:
                _end_audit(db, root_id, ap.auditor_id)
            return None
        head = _commit(ws, tracked_only=True)
        if ws is None or head is None:
            if not active:
                _end_audit(db, root_id, ap.auditor_id)
            return None
        if active and running is not None:
            if ap.audit_sha == head or running.status == "starting" or not agents.is_alive(running):
                return None
            try:
                agents.close(db, running.id)
            except agents.CloseUnconfirmed:
                return None
        ms = db.milestones(root_id)
        if not all(ready_to_publish(db, m) for m in ms):
            return None
        publication = any(m.status != "passed" for m in ms)
        try:
            cfg = cfg or workspace_config(ws, session=True)
            profile, _ = agents._review_choice(db, ws, None, cfg)
            prompt = audit_prompt(db, ap, head, publication=publication)
            auditor = agents.spawn(db, ws, profile, prompt=prompt, parent_id=root_id,
                                   mode="review", background_setup=True, agent_name="reviewer")
        except Exception:
            _end_audit(db, root_id, ap.auditor_id, ms)
            raise
        with db.tx() as c:
            current = db.get_autopilot(root_id)
            if (current and current.state == "auditing" and current.auditor_id == ap.auditor_id
                    and db.milestones(root_id) == ms):
                if publication:
                    c.execute("INSERT OR REPLACE INTO agent_marks(agent_id,kind,value) VALUES(?,?,?)",
                              (root_id, "publication_auditor", auditor.id))
                db.update_autopilot(root_id, auditor_id=auditor.id, audit_sha=head, audit_ok=None)
                bus.publish_agent(db, "autopilot.audit_started", root_id, auditor_id=auditor.id, sha=head)
                return auditor
        agents.close(db, auditor.id)
        return None


def record_accepted_decision(db: DB, root_id: str, decision: str) -> None:
    """Record a supervisor/user-accepted scope exclusion or decision into persistent audit history."""
    ap = db.get_autopilot(root_id)
    entry = f"Accepted decision / scope exclusion:\n{decision.strip()}"
    new_history = ((ap.audit_history + "\n\n" + entry) if (ap and ap.audit_history) else entry)
    db.update_autopilot(root_id, audit_history=new_history, audit_sha=None, audit_ok=None, auditor_id=None, state="running")
    bus.publish_agent(db, "autopilot.audit_decision", root_id, decision=decision.strip()[:1000])


def record_audit(db: DB, root_id: str, approved: bool, summary: str, *, auditor_id: str | None = None) -> str:
    """The auditor's verdict. Returns the message for the supervisor."""
    root = db.get_agent(root_id)
    ws = db.get_workspace(root.workspace_id) if root else None
    now = _commit(ws, tracked_only=True)
    with db.tx():
        ap = db.get_autopilot(root_id)
        if ap is None or (auditor_id is not None and ap.auditor_id != auditor_id):
            return "[brindle] This audit is no longer current."
        ms = db.milestones(root_id)
        complete = bool(ms) and all(m.status == "passed" for m in ms)
        local_audit = (ap.auditor_id and ap.auditor_id == db.mark(root_id, "publication_auditor")
                       and ms and all(ready_to_publish(db, m) for m in ms))
        if ap.state != "auditing" or (approved and not (complete or local_audit)):
            db.update_autopilot(root_id, auditor_id=None, audit_ok=None,
                                state="running" if ap.state == "auditing" else ap.state)
            return "[brindle] The goal changed during the audit. Check the milestones again."
        text = _apply_audit(db, ap, approved, summary, now, complete)
        bus.publish_agent(db, "autopilot.audit", root_id, approved=approved, sha=ap.audit_sha)
    if not approved and ws is not None:
        escapes.audit_gaps(db, ws.repo_root, summary)
    return text


def _apply_audit(db: DB, ap: Autopilot, approved: bool, summary: str, now: str | None, complete: bool) -> str:
    root_id = ap.root_id
    sha = (ap.audit_sha or "")[:8]
    entry = f"Audit of {sha} ({'approved' if approved else 'gaps found'}):\n{summary.strip()}"
    new_history = ((ap.audit_history + "\n\n" + entry) if ap.audit_history else entry)
    if approved and (now is None or now != ap.audit_sha):
        # Work landed (or is uncommitted) since the audit began: an approval of
        # the old commit says nothing about it, so the goal stays open.
        db.update_autopilot(root_id, state="running", note=None, audit_ok=1, auditor_id=None,
                            audit_history=new_history)
        return (f"[brindle] Completion audit of {sha}: approved, but your checkout has changed since "
                "it started, so the goal isn't reached yet. Commit any changes and call "
                f"check_milestone to audit the current commit.\n\n{summary}")
    if approved and not complete:
        db.update_autopilot(root_id, state="running", note=None, audit_ok=1, auditor_id=None,
                            audit_history=new_history)
        return f"[brindle] Audit approved the local work at {sha}. After-push checks remain open.\n\n{summary}"
    if approved:
        db.update_autopilot(root_id, state="done", note=None, audit_ok=1, auditor_id=None,
                            audit_history=new_history)
        db.bump_progress(root_id)
        return (f"[brindle] Completion audit of {sha}: APPROVED. Every milestone passes and the "
                f"auditor found the goal fully delivered: the goal is reached. Tell the user."
                f"\n\n{summary}")
    audit_fails = new_history.count("(gaps found)")
    if audit_fails >= MAX_AUDIT_PASSES:
        db.update_autopilot(root_id, state="blocked", note=summary.strip()[:4000], audit_ok=0,
                            auditor_id=None, audit_history=new_history, nudges=0)
        return (f"[brindle] Completion audit of {sha}: GAPS FOUND (persistent after {audit_fails} passes). "
                "Autopilot paused to avoid an unbounded audit loop. Review the findings below with the "
                "user: either address the remaining gaps, or record them as accepted scope decisions "
                "with `record_audit_decision`, then call check_milestone."
                f"\n\n{summary}")

    db.update_autopilot(root_id, state="running", note=summary.strip()[:4000], audit_ok=0,
                        auditor_id=None, audit_history=new_history)
    return (f"[brindle] Completion audit of {sha}: GAPS FOUND. The goal isn't reached yet. "
            "If a finding is an accepted scope choice or "
            "trade-off, record it with `record_audit_decision(finding, rationale)` so subsequent audits "
            "do not re-raise it. Otherwise close each gap below (and where a check let a gap through, "
            "tighten it with set_goal), commit, and call check_milestone to re-audit."
            f"\n\n{summary}")


# -- progress -----------------------------------------------------------------


def phase_commit(db: DB, ms: list[Milestone], phase: str) -> str | None:
    """The commit every milestone of ``phase`` checked in the session's own
    checkout last passed on, or None when they didn't pass on one (a dirty
    checkout records no commit)."""
    own = [m for m in ms if m.phase_name == phase and not m.repo and not push_target(db, m)]
    shas = {m.passed_sha for m in own} | {m.checked_sha for m in own}
    return shas.pop() if len(shas) == 1 and None not in shas else None


def landing_on(db: DB, root_id: str) -> bool:
    """Whether brindle lands the session's completed phases itself: only when
    the repo's ``phase_prs`` setting turns it on (off by default)."""
    root = db.get_agent(root_id)
    ws = db.get_workspace(root.workspace_id) if root else None
    return bool(ws and load_repo_config(ws.repo_root).phase_prs is True)


def phase_landing(db: DB, root_id: str, now: float | None = None, *,
                  newly_passed: bool = False) -> None:
    """Queue a landing once per completed goal phase, or daily after progress.

    The claim and inbox message commit together. Unphased progress during
    the cooldown stays pending until a later check or sweep can announce it.
    A completed phase while later milestones remain is landed by brindle
    itself (``phase_prs``, routes_actions.land_phase_prs), pinned to the
    commit its checks passed on, only when ``landing_on``; otherwise nothing
    is pushed. The goal's last phase goes to the end-of-goal PR the person opens.
    """
    from brindle import agents

    now = time.time() if now is None else now
    root = db.get_agent(root_id)
    if root is None:
        return
    held = agents._holds_for(db, root)
    landing = landing_on(db, root_id)
    queued = []
    with db.tx() as c:
        ms = db.milestones(root_id)
        phases = {m.phase_name for m in ms if m.phase_name}
        complete = [phase for phase in sorted(phases)
                    if all(m.status == "passed" for m in ms if m.phase_name == phase)]
        if not phases and ms:
            c.execute("INSERT INTO phase_landings (root_id, phase, pending) VALUES (?, '', ?) "
                      "ON CONFLICT(root_id, phase) DO UPDATE SET pending=MAX(pending, excluded.pending)",
                      (root_id, int(newly_passed)))
            complete = [""]
        for phase in complete:
            previous = c.execute("SELECT notified_at, pending FROM phase_landings "
                                 "WHERE root_id=? AND phase=?", (root_id, phase)).fetchone()
            if phase:
                if previous is not None:
                    continue
            elif not previous["pending"] or (previous["notified_at"] is not None
                                             and now - previous["notified_at"] < 86400):
                continue
            subject = (f"Every milestone in phase {phase!r} has passed." if phase
                       else "Milestones have passed since the last landing notice.")
            message = (f"[brindle autopilot] {subject} Open or push the session PR now." if landing else
                       f"[brindle autopilot] {subject} Phase landing is off (phase_prs), so brindle pushes "
                       "nothing; push or open a PR only if the person asks.")
            pin = phase_commit(db, ms, phase) if phase else None
            if landing and pin and any(m.status != "passed" for m in ms):
                c.execute("INSERT OR IGNORE INTO phase_prs (root_id, phase, sha) VALUES (?,?,?)",
                          (root_id, phase, pin))
                message = (f"[brindle autopilot] {subject} brindle is landing it: opening the session PR, "
                           f"or pushing to the open one, at {pin[:12]}, the commit the phase's checks passed "
                           "on. You're told if it can't.")
            c.execute("INSERT INTO phase_landings (root_id, phase, notified_at, pending) VALUES (?,?,?,0) "
                      "ON CONFLICT(root_id, phase) DO UPDATE SET notified_at=excluded.notified_at, pending=0",
                      (root_id, phase, now))
            cur = c.execute("INSERT INTO inbox (agent_id, body, created_at, held) VALUES (?,?,?,?)",
                            (root_id, message, now, int(held)))
            queued.append(cur.lastrowid)
    for message_id in queued:
        bus.publish_agent(db, "message.queued", root_id, message_id=message_id, sender_id=None, held=held)
    if queued:
        agents._notify_supervisor(db, root)


MARK = {"passed": "✓", "failed": "✗", "not_done": "○", "regressed": "✗", "pending": "○",
        "working": "◐", "waiting": "◌", "checking": "◌"}


def state_text(m: Milestone) -> str | None:
    """The plain words for a milestone's last check, or None if it passed or
    was never checked."""
    if m.state == "failed":
        return f"couldn't run: {m.state_why}" if m.state_why else "couldn't run"
    return {"not_done": "not done yet", "regressed": "regressed"}.get(m.state or "")


def milestone_phases(db: DB, root_id: str, *, tree: list[Agent] | None = None) -> dict[int, str]:
    """Each milestone's user-facing phase by id: ``done`` (its check passed),
    ``in_review`` or ``in_progress``. Only the session's current milestone
    (the first unverified) can be in review: while a milestone check runs for
    the session, or once every worker has reported and a branch is still in
    review or checks. Regressed, not-done and failed milestones are in progress."""
    ms = db.milestones(root_id)
    current = next((m for m in ms if m.status != "passed"), None)
    ap = db.get_autopilot(root_id)
    in_review = False
    if current is not None:
        if ap is not None and checking(ap):
            in_review = True
        else:
            from brindle import agents

            # Session rows only: a reported worker's branch stays in review or
            # checks after its process exits.
            if tree is None:
                tree = agents.tree(db, root_id)
            live = [a for a in tree[1:] if a.mode in agents.REPORTING_MODES]
            reviewing = building = False
            for a in live:
                closed = a.status in ("paused", "done")
                if a.mode == "review":
                    reviewing |= not closed and a.result is None and not agents.review_moot(db, a)
                elif a.pipeline == "reviewing":
                    reviewing = True      # a closed worker's branch is still in checks
                elif not closed and a.pipeline != "ready" and (
                        a.result is None or a.status in BUSY or a.pipeline):
                    building = True
            in_review = reviewing and not building
    return {m.id: "done" if m.state == "passed" else
            "in_review" if in_review and m is current else "in_progress" for m in ms}


STAGES = ("working", "checks", "review", "merging")   # a branch's way from its brief to its merge
ESTIMATE_RUNS = 5        # samples preferred before falling back across repositories
ESTIMATE_DAYS = 14
ESTIMATE_BUILD = 1200.0
ESTIMATE_MERGE = 1200.0


@dataclass(frozen=True)
class _GoalHistory:
    database: object
    source: tuple
    cutoff: float
    extent: tuple
    pending: dict
    open_at: dict
    typical: Callable[[str, str | None], float]


_GOAL_HISTORY_LOCK = Lock()
# Keep only the latest input snapshot and its estimates. Each request can
# verify it against its own connection, including writes from other processes.
_goal_history: _GoalHistory | None = None


def _goal_typical(db: DB, since: float, now: float) -> Callable[[str, str | None], float]:
    """Share timing estimates across sessions and the daemon's per-request connections."""
    from weakref import ref
    from brindle.db import _file_id

    global _goal_history

    day = time.strftime("%Y-%m-%d", time.gmtime(since))
    today = time.strftime("%Y-%m-%d", time.gmtime(now))
    file_id = _file_id(db.path) if db.path not in ("", ":memory:") else None
    database = (db.path, file_id) if file_id is not None else ref(db.conn)
    with _GOAL_HISTORY_LOCK:
        cached = _goal_history
    previous = cached if cached is not None and cached.database == database else None
    with db.snapshot() as conn:
        durable = conn.execute("SELECT day, repo_root, stage, samples FROM stage_timings WHERE day>=?",
                               (day,)).fetchall()
        opened = bus.open_stages(conn)
        legacy = conn.execute(
            "SELECT w.repo_root, a.profile, a.reviewing_since-a.created_at AS duration"
            " FROM agents a JOIN workspaces w ON w.id=a.workspace_id"
            " WHERE a.created_at>=? AND a.reviewing_since<=?"
            " AND a.reviewing_since>a.created_at AND a.result IS NOT NULL"
            " AND a.mode IN ('assign', 'handoff', 'handoff_detached')", (since, now)).fetchall()
        source = (opened, day, today, durable, legacy)
        # Compare and fetch under one snapshot with the durable rows. A prune
        # can move both completed and open samples to the durable tables.
        last_id = previous.extent[1] if previous else 0
        first, last, count, prefix_count, previous_count = bus.stage_event_extent(
            conn, now, last_id, previous.cutoff if previous else now)
        extent = (first, last, count)
        # A previously future-dated event can enter inside the replay order.
        # Compare both windows to distinguish that from deletions in the prefix.
        append_only = (previous is not None and first == previous.extent[0]
                       and prefix_count == previous_count == previous.extent[2]
                       and opened == previous.source[0])
        if append_only and extent == previous.extent:
            if source == previous.source:
                return previous.typical
            rows = []
        else:
            rows = bus.stage_event_rows(conn, now, after_id=last_id if append_only else None)

    if append_only and not rows:
        pending, open_at = previous.pending, previous.open_at
    else:
        pending, open_at = bus.replay_stage_events(rows, previous.open_at if append_only else opened)
        if append_only:
            pending = {**previous.pending,
                       **{key: previous.pending.get(key, []) + samples for key, samples in pending.items()}}
    history = [(ended, repo, stage, json.loads(samples)) for ended, repo, stage, samples in durable]
    history.extend((ended, repo, stage, samples)
                   for (ended, repo, stage), samples in pending.items() if ended >= day)
    typical = _goal_timing_estimates(history, legacy, today)
    with _GOAL_HISTORY_LOCK:
        if _goal_history is cached:
            _goal_history = _GoalHistory(database, source, now, extent, pending, open_at, typical)
    return typical


def _goal_timing_estimates(history, legacy, today: str) -> Callable[[str, str | None], float]:
    import statistics

    # Compare today's completed work with its usual duration, stage by stage:
    # a slow machine affects builds and checks in every repository.
    by_stage: dict[str, tuple[list[float], list[float]]] = {}
    for ended, _, stage, samples in history:
        usual, recent = by_stage.setdefault(stage, ([], []))
        if ended <= today:
            (recent if ended == today else usual).extend(s for s in samples if s > 0)
    ratios = []
    for usual, recent in by_stage.values():
        if len(usual) >= ESTIMATE_RUNS and recent:
            ratios.append(statistics.median(recent) / statistics.median(usual))
    load = max(1.0, statistics.median(ratios)) if ratios else 1.0

    rows_by_repo: dict[str | None, list] = {None: []}
    old_by_repo: dict[str | None, list] = {None: []}
    for ended, repo, stage, samples in history:
        # Normalize today's measurements before applying the penalty once.
        factor = load if ended == today else 1.0
        row = (stage, [s / factor for s in samples if s > 0])
        rows_by_repo[None].append(row)
        rows_by_repo.setdefault(paths.key(repo), []).append(row)
    for repo, profile, duration in legacy:
        old_by_repo[None].append((profile, duration))
        old_by_repo.setdefault(paths.key(repo), []).append((profile, duration))

    @lru_cache(maxsize=128)
    def typical(repo: str, profile: str | None = None) -> float:
        candidates = []
        # Prefer repo/profile, then repo-wide, then the same across all repos.
        # Keep durable and legacy samples separate to avoid counting builds twice.
        for scope in (paths.key(repo), None):
            rows = rows_by_repo.get(scope, ())
            old = old_by_repo.get(scope, ())
            if profile is None:
                candidates.append([s for stage, values in rows if stage == "report_to_merge" for s in values])
            else:
                candidates.extend((
                    [s for stage, values in rows if stage == f"build:{profile}" for s in values],
                    [duration for p, duration in old if p == profile],
                    [s for stage, values in rows if stage.startswith("build:") for s in values],
                    [duration for _, duration in old],
                ))
        samples = next((s for s in candidates if len(s) >= ESTIMATE_RUNS),
                       next((s for s in candidates if s), []))
        return (statistics.median(samples) if samples else
                ESTIMATE_BUILD if profile is not None else ESTIMATE_MERGE) * load

    return typical


def _goal_eta(db: DB, tree: list[Agent], live: list[Agent], now: float) -> float:
    """Remaining critical path through workers and queued dependencies, then goal checks/audit."""
    import statistics
    from brindle import agents, fair_share, tasks
    from brindle.db import Task

    since = now - ESTIMATE_DAYS * 86400
    typical = _goal_typical(db, since, now)

    def progress_remaining(usual: float, began: float, rounds: int = 0) -> float:
        elapsed = max(0.0, now - began)
        # Surviving a typical duration means the work is longer than typical.
        # Extend with observed effort rather than pinning an overdue run at 1m.
        return max(60.0, usual / (rounds + 1) - elapsed, elapsed / (4 * (rounds + 1)))

    def report_remaining(merge: float, reported: float, worker: Agent | None = None) -> float:
        if worker is not None and worker.pipeline == "ready":
            return max(60.0, merge * 0.1, max(0.0, now - reported) * 0.1)
        return progress_remaining(merge, reported, (worker.pipeline_rounds or 0) if worker else 0)

    remaining: dict[str, float] = {}
    for a in live:
        ws = db.get_workspace(a.workspace_id)
        repo = ws.repo_root if ws else ""
        merge = typical(repo)
        if a.pipeline in ("ready", "reviewing", "fixing") and a.reviewing_since:
            remaining[a.id] = report_remaining(merge, a.reviewing_since, a)
        else:
            build = typical(repo, a.profile)
            release = progress_remaining(build, a.created_at)
            remaining[a.id] = release + merge

    ids = {a.id for a in tree}
    queued = {t.id: t for t in db.list_tasks() if t.caller_id in ids
              and t.state in (*tasks.QUEUED, "starting") and t.agent_id not in remaining}
    dependencies: dict[str, list[str]] = {}
    durations: dict[str, tuple[float, float]] = {}
    for t in queued.values():
        ws = db.get_workspace(t.caller_ws_id)
        build, merge = typical(t.repo_root, t.profile), typical(t.repo_root)
        durations[t.id] = (build, merge)
        dependencies[t.id] = []
        if ws is None:
            continue
        session_repos = tasks._session_repos(db, ws, t.caller_id)
        for dep in json.loads(t.depends_on or "[]"):
            try:
                _, upstream, branch = tasks._resolve_dependency(db, ws, dep, session_repos, dependent_task_id=t.id)
            except agents.AgentError:
                continue  # unresolved external work still gets a bounded estimate
            if upstream is not None and upstream.id in queued:
                dependencies[t.id].append(f"task:{upstream.id}")
            elif upstream is not None and upstream.state == "merged":
                continue
            else:
                worker = next((a for a in live if a.id == dep or
                               (branch is not None and a.workspace_id == branch.id)), None)
                if worker is not None:
                    dependencies[t.id].append(worker.id)
    home = db.get_workspace(tree[0].workspace_id)
    if home is not None:
        claimed = {db.agent_milestone(a.id) for a in live}
        claimed.update(db.task_milestone(t.id) for t in queued.values())
        repos = {r.alias: r.repo_root for r in db.session_repos(tree[0].id)}
        for m in db.milestones(tree[0].id):
            if m.status == "passed" or m.title in claimed:
                continue
            repo = repos.get(m.repo, home.repo_root)
            task_id = f"milestone:{m.id}"
            queued[task_id] = Task(task_id, repo, None, tree[0].id, home.id, m.profile or "", m.title,
                                   "assign", 1, None, None, None, None, "pending", now + m.position)
            durations[task_id] = (typical(repo, m.profile or ""), typical(repo))
            dependencies[task_id] = []
    if queued:
        cap = fair_share.limit()
        # delegate/check_capacity use the owning session's configuration even
        # when a task or milestone targets an attached repository.
        session_cap = load_repo_config(home.repo_root).max_agents if home else 0
        with db.snapshot():
            occupants = [a for a in db.list_agents() if a.mode in fair_share.WORKER_MODES
                         and a.status in ("starting", "processing") and agents.runs_process(a)]
            claims = [t for t in db.list_tasks(state="starting") if not t.agent_id]

        def release_at(repo: str | None, profile: str, began: float) -> float:
            return progress_remaining(typical(repo or "", profile), began)

        def worker_release(a: Agent) -> float:
            ws = db.get_workspace(a.workspace_id)
            if a.pipeline == "fixing" and a.reviewing_since:
                # Fixing occupies a slot until its next report.
                return report_remaining(typical(ws.repo_root if ws else ""), a.reviewing_since, a)
            if a.pipeline in ("ready", "reviewing") and a.reviewing_since:
                return 0.0
            return release_at(ws.repo_root if ws else None, a.profile, a.created_at)

        releases = [worker_release(a) for a in occupants]
        session_releases = [worker_release(a) for a in live if a.status not in ("paused", "done")]
        for t in claims:
            release = release_at(t.repo_root, t.profile, t.started_at or t.created_at)
            releases.append(release)
            if t.caller_id in ids:
                session_releases.append(release)
            if t.id in queued:
                # A claimed task already owns both slots; don't schedule it twice.
                remaining[f"task:{t.id}"] = release + durations[t.id][1]
                del queued[t.id]

        def slots_for(limit: int, occupied: list[float]) -> list[float]:
            if limit <= 0:
                return [0.0] * max(1, len(queued))
            # If already over capacity, enough workers must report first.
            slots = sorted(occupied, reverse=True)[:limit]
            return slots + [0.0] * max(0, limit - len(slots))

        slots = slots_for(cap, releases)
        session_slots = slots_for(session_cap, session_releases)
        while queued:
            candidates = []
            for t in queued.values():
                deps = dependencies[t.id]
                if all(dep in remaining for dep in deps):
                    ready = max((remaining[dep] for dep in deps), default=0.0)
                    start = max(min(slots), min(session_slots), ready)
                    candidates.append((start, t.created_at, t.id))
            if not candidates:
                # A broken dependency graph has no launch order yet. Budget the
                # unresolved work serially until the supervisor repairs it.
                start = max(min(slots), min(session_slots), max(remaining.values(), default=0.0))
                candidates = [(start, t.created_at, t.id) for t in queued.values()]
            start, _, task_id = min(candidates)
            build, merge = durations[task_id]
            # Reporting releases the execution slot; merging releases dependants.
            slots[slots.index(min(slots))] = start + build
            session_slots[session_slots.index(min(session_slots))] = start + build
            remaining[f"task:{task_id}"] = start + build + merge
            del queued[task_id]
    if not remaining:
        return typical(home.repo_root if home else "")
    home = db.get_workspace(tree[0].workspace_id)
    overhead: dict[str, list[float]] = {"check": [], "audit": []}
    opened: dict[tuple[str, str], float] = {}
    if home is not None:
        for r in db.conn.execute(
                f"SELECT agent_id, ts, kind, payload FROM events WHERE {paths.sql_same('repo_root')}"
                " AND ts>=? AND ts<=?"
                " AND kind IN ('autopilot.checking', 'autopilot.audit_started', 'autopilot.audit') ORDER BY id",
                (paths.sql_arg(home.repo_root), since, now)):
            check = r["kind"] == "autopilot.checking"
            stage = "check" if check else "audit"
            key = (r["agent_id"], stage)
            start = json.loads(r["payload"]).get("checking") if check else r["kind"] == "autopilot.audit_started"
            if start:
                opened.setdefault(key, r["ts"])
            elif key in opened:
                overhead[stage].append(max(0.0, r["ts"] - opened.pop(key)))
    return max(remaining.values()) + sum(statistics.median(s) for s in overhead.values() if len(s) >= ESTIMATE_RUNS)


@lru_cache(maxsize=256)
def _goal_commit_log(path: str, head: str, since: int) -> str:
    """History is immutable at a commit; ages are recomputed by the reader."""
    from brindle import git

    return git.out(["log", f"--since=@{since}", "--format=%H %ct", "-n", "500", head], path)


def goal_activity(db: DB, root_id: str, now: float | None = None, *, tree: list[Agent] | None = None) -> dict:
    """What session ``root_id`` is doing now, for the sidebar's goal summary.

    ``stage``: the earliest stage any of its branches is at (``STAGES``; a
    milestone check counts as checks; a busy supervisor with neither is
    working), None when nothing runs or the session is paused. Commits made
    since the session started, in its checkout and its live branches'
    worktrees: ``commits_last_hour`` and ``last_commit_at``. ``eta_seconds``:
    remaining critical path through live branches, queued dependencies and
    unclaimed milestones within the worker limit, plus known check/audit
    overhead. Sparse history falls back across repos, then to fixed durations."""
    from brindle import agents, git, status_cache

    now = time.time() if now is None else now
    ap = db.get_autopilot(root_id)
    if tree is None:
        tree = agents.tree(db, root_id)
    if not tree:
        return {"stage": None, "commits_last_hour": 0, "last_commit_at": None, "eta_seconds": None,
                "checking": False, "auditing": False}
    boss = tree[0]
    closed = ("paused", "done")
    reviewed = {a.workspace_id for a in tree[1:] if a.mode == "review" and a.status not in closed
                and a.result is None and not agents.review_moot(db, a)}
    stages, live, paths = set(), [], set()
    for a in tree[1:]:
        if a.mode == "review" or a.mode not in agents.REPORTING_MODES:
            continue
        if a.pipeline == "ready":
            stages.add("merging")
        elif a.pipeline == "reviewing":
            stages.add("review" if a.workspace_id in reviewed else "checks")
        elif a.status not in closed and (a.result is None or a.status in BUSY or a.pipeline):
            stages.add("working")
        else:
            continue
        live.append(a)
        ws = db.get_workspace(a.workspace_id)
        if ws is not None:
            paths.add(ws.path)
    if ap is not None and checking(ap):
        stages.add("checks")
    if not stages and boss.status in ("starting", "processing"):
        stages.add("working")      # the supervisor doing the work itself
    # A paused session starts nothing until its resume: its branches keep their pipeline state, but nothing runs.
    stage = None if boss.status == "paused" else next((s for s in STAGES if s in stages), None)

    home = db.get_workspace(boss.workspace_id)
    if home is not None:
        paths.add(home.path)
    commits: dict[str, float] = {}
    for path in paths:
        try:
            head = status_cache.read_head(path)
            since = int(boss.created_at)
            # An unreadable ref is unknown: never reuse a previous checkout's history.
            log = (_goal_commit_log(path, head, since) if head else
                   _goal_commit_log.__wrapped__(path, "HEAD", since))
        except (git.GitError, OSError):
            continue
        for line in log.splitlines():
            sha, _, at = line.partition(" ")
            if at.isdigit():
                commits[sha] = float(at)

    unfinished = ap is not None and ap.goal and ap.state != "done"
    eta = (_goal_eta(db, tree, live, now)
           if home is not None and (ap is None or ap.state != "done")
           and (stage is not None or unfinished) else None)
    return {"stage": stage, "commits_last_hour": sum(at > now - 3600 for at in commits.values()),
            "last_commit_at": max(commits.values(), default=None), "eta_seconds": eta,
            "checking": ap is not None and checking(ap), "auditing": ap is not None and ap.state == "auditing"}


def counts(db: DB, root_id: str) -> tuple[int, int]:
    ms = db.milestones(root_id)
    return sum(m.status == "passed" for m in ms), len(ms)


def work_state(db: DB, root_id: str, panes: dict[str, bool] | None = None) -> str | None:
    """Display-only: "checking", "working" or "waiting" while the session has work in
    flight, else None. A failed milestone's last check is stale then, so it
    shouldn't read as a plain failure. Never stored on the milestone.
    ``panes``: as for ``active_workers``.

    shortcut: work isn't tied to a milestone, so any in-flight work marks every
    failed milestone; upgrade if tasks get a milestone link."""
    from brindle import login_pause

    ap = db.get_autopilot(root_id)
    if ap is not None and checking(ap):
        return "checking"
    if (ap is not None and (ap.state == "usage_paused" or ap.external_wait)) or login_pause.paused(db, root_id):
        return "waiting"
    live = active_workers(db, root_id) if panes is None else active_workers(db, root_id, panes=panes)
    if any(a.status != "waiting" for a in live):
        return "working"
    if live or any(root_of(db, t.caller_id) == root_id
                   for t in db.list_tasks(state="pending") if t.caller_id):
        return "waiting"
    return None


def progress(db: DB, root_id: str, *, in_flight: bool = True) -> str:
    """Render live progress, or recorded results for a completed check report.

    A completed report must not inherit the background flag: the helper keeps
    it set until delivery finishes, so concurrent readers still see checking.
    """
    ap = db.get_autopilot(root_id)
    if ap is None:
        return "No goal is set up for this session."
    head = "Goal progress"
    if not ap.goal:
        return (f"{head}. No goal yet: call set_goal with a goal and milestones derived from the "
                "user's request (ask what we're building only if there is no request).")
    done, total = counts(db, root_id)
    lines = [f"{head}. Goal: {ap.goal}", f"{done} of {total} milestones verified."]
    if waiting := wait_summary(ap):
        lines.append(waiting)
    ms = db.milestones(root_id)
    if marked := db.mark(root_id, RECHECK_DEFERRED):
        deferred = set(json.loads(marked))
        positions = ", ".join(str(m.position) for m in ms if m.id in deferred)
        if positions:
            lines.append(f"Milestone rechecks deferred until before the session PR: {positions}.")
    w = work_state(db, root_id) if in_flight and any(m.status == "failed" for m in ms) else None
    fixes = [m for m in ms if m.kind == SMALL_FIX]
    if fixes:   # counted, not listed: the app lists them; the supervisor re-reads this every turn
        merged = sum(m.status == "passed" for m in fixes)
        lines.append(f"Small fixes: {merged} of {len(fixes)} merged (no checks; each finishes when its branch merges).")
    for m in ms:
        if m.kind == SMALL_FIX:
            continue
        where = f"@{m.repo}: " if m.repo else ""
        how = f"check: `{where}{m.check_cmd}`" if m.check_cmd else "NO CHECK: propose one with set_goal"
        when = f", last checked {time.strftime('%H:%M', time.localtime(m.checked_at))}" if m.checked_at else ""
        who = f", profile: {m.profile}" if m.profile else ""
        shown = w if m.status == "failed" and w else (m.state or m.status)
        label = state_text(m)
        if shown == "checking":
            stale = ", checking…"
            when = ""
        else:
            stale = f", last check: {label}" if label and shown != m.state else (f", {label}" if label else "")
        lines.append(f"  {MARK.get(shown, '·')} {m.position}. {m.title} ({how}{who}{when}{stale})")
    if ap.state == "done":
        lines.append("Goal reached: every milestone passes. Nothing left to do; tell the user.")
    elif ap.state in ("blocked", "stalled") and ap.note:
        lines.append(f"{ap.state.capitalize()}: {ap.note}")
    elif ap.state == "auditing":
        lines.append("Completion audit running: the goal isn't reached until it approves.")
    elif ap.audit_ok == 0 and ap.note:
        lines.append(f"Completion audit found gaps:\n{ap.note}")
    return "\n".join(lines)


def check_summary(db: DB, root_id: str, position: int | None, text: str) -> str:
    """The one line pushed after a milestone check: the result, how many
    milestones are verified, and a REGRESSED note. ``text`` is what
    check_milestones returned; the full progress stays in get_progress."""
    from brindle.agents import first_line

    ms = db.milestones(root_id)
    done, total = counts(db, root_id)
    if not ms:
        return first_line(text)
    chosen = [m for m in ms if position is None or m.position == position]
    parts = []
    for m in chosen if position is not None else [m for m in ms if m.status == "failed"]:
        if m.status == "failed":
            result = f"Milestone {m.position} {MARK.get(m.state or 'failed')} {state_text(m) or 'not done yet'}"
            if not push_target(db, m) or _CHECK_OUTPUT.format(m=m) in text:
                result += f": {first_line(m.output or 'no output')}"
            parts.append(result)
        else:
            parts.append(f"Milestone {m.position} {MARK.get(m.status, '·')} {m.status}")
    head = "; ".join(parts) or "Milestone check"
    head += f" ({done} of {total} verified)"
    first = text.splitlines()[0] if text else ""
    if first.startswith("REGRESSED:"):
        head += f". {first}"
    if GOAL_REACHED in text.splitlines():
        head += ". Goal reached: tell the user"
    elif ms and done == total:
        head += ". Not done yet: completion audit pending, has gaps, or needs a commit"
    return head


# -- workers and the cap ----------------------------------------------------------


BUSY = ("starting", "processing", "waiting")
IDLE_GRACE_SECONDS = 60  # how long a worker may sit idle and unreported before it's called out


def active_workers(db: DB, root_id: str, *, reviewers: bool = True,
                   panes: dict[str, bool] | None = None,
                   pane_reader: Callable[[Agent], dict[str, bool] | None] | None = None) -> list[Agent]:
    """Agents in the session still working: not yet reported, or back at work
    after reporting (e.g. on review feedback). Includes workers stalled idle
    and unreported past the grace period; see ``stalled_workers`` and
    ``working_workers`` to tell those apart. ``panes``: a tmux.list_panes()
    snapshot to judge liveness by (agents.is_alive), when the caller has one.
    A ``pane_reader`` can load that snapshot on the first worker that needs it."""
    from brindle import agents

    def alive(worker: Agent) -> bool:
        snapshot = pane_reader(worker) if pane_reader is not None else panes
        return agents.is_alive(worker) if snapshot is None else agents.is_alive(worker, snapshot)

    return [a for a in agents.tree(db, root_id)[1:]
            if a.mode in agents.REPORTING_MODES and (reviewers or a.mode != "review")
            and (a.result is None or a.status in BUSY or a.pipeline)
            and a.status not in ("paused", "done")
            and alive(a)
            and not agents.review_moot(db, a)]


def split_workers(db: DB, root_id: str, *, screen: bool = False,
                  panes: dict[str, bool] | None = None) -> tuple[list[Agent], list[Agent]]:
    """``active_workers`` split into (working, stalled). Stalled: idle without
    reporting a result for more than ``IDLE_GRACE_SECONDS``. Claude Code
    already reminded them once to call report_result (see agents.handle_hook's
    "stop" case); past the grace period they won't be reminded again on their
    own, so the supervisor has to check on them itself. Working: the rest,
    still expected to report on their own.

    Only workers whose provider reports idle through hooks can stall this way
    (Codex and shell workers never leave 'unknown'). A stale 'idle' can also
    outlive the turn after it, so with ``screen`` a worker with a screen to
    read is only stalled when the screen shows it idle too (its status is
    reconciled otherwise). That sleeps between samples, so only the Stop hook
    asks for it, and only for idle, unreported workers past the grace period.
    Without it (the dashboard), the status is taken as it stands."""
    from brindle import agents
    from brindle.providers import get_provider

    now = time.time()
    working, stalled = [], []
    for a in (active_workers(db, root_id) if panes is None
              else active_workers(db, root_id, panes=panes)):
        maybe = (a.result is None and a.status == "idle" and a.plan_state != "proposed"
                 and get_provider(a.provider).uses_hooks
                 and now - (a.status_since or a.created_at) >= IDLE_GRACE_SECONDS)
        if maybe and (not screen or a.headless or agents.screen_status(db, a, samples=2) == "idle"):
            stalled.append(a)
        else:
            working.append(a)
    return working, stalled


def stalled_workers(db: DB, root_id: str) -> list[Agent]:
    """Active workers the supervisor has to check on; see ``split_workers``."""
    return split_workers(db, root_id)[1]


def working_workers(db: DB, root_id: str, panes: dict[str, bool] | None = None) -> list[Agent]:
    """Active workers still expected to report on their own; see ``split_workers``."""
    return (split_workers(db, root_id) if panes is None else split_workers(db, root_id, panes=panes))[0]


def check_capacity(db: DB, caller_id: str | None, cfg: RepoConfig) -> None:
    """Refuse a new worker beyond ``max_agents``. Reviewers don't count: they
    are short, and holding up a review would hold up every merge."""
    if not caller_id or cfg.max_agents <= 0:
        return
    busy = active_workers(db, root_of(db, caller_id), reviewers=False)
    if len(busy) >= cfg.max_agents:
        raise AutopilotError(
            f"{len(busy)} workers are already running, the most allowed at once "
            f"(max_agents in .brindle/config.json). Wait for one to report, then try again."
        )


# -- Claude usage -------------------------------------------------------------------


def record_usage(status: dict) -> None:
    """Keep the plan usage Claude Code gives its status line (Claude.ai
    subscriptions only)."""
    from brindle import quota

    quota.record_claude(status)


def usage() -> dict | None:
    """The fullest recent usage window: {"window", "used", "resets_at"}, or None."""
    from brindle import quota

    q = quota.get("claude")
    w = quota.fullest(q) if q else None
    if w is None:
        return None
    name = {300: "five_hour", 1440: "daily", 10080: "seven_day", 43200: "monthly"}.get(
        w.minutes or 0, f"{w.minutes}m" if w.minutes else "usage")
    return {"window": name, "used": w.used, "resets_at": w.resets_at}


def usage_note(u: dict) -> str:
    window = {"five_hour": "5-hour", "daily": "daily", "seven_day": "weekly", "monthly": "monthly"}.get(
        u["window"], u["window"])
    resets = ""
    if isinstance(u.get("resets_at"), (int, float)):
        from brindle import quota

        resets = f", resets {quota.clock(u['resets_at'])}"
    return f"Claude usage at {u['used']:.0f}% of the {window} limit{resets}"


def limit_reached(db: DB, agent: Agent, until: float | None = None) -> str | None:
    """A turn failed on its provider's usage limit (provider_health's
    ``limited``, lifting at ``until`` where known): stop pushing until it
    lifts. Only Claude's window is tracked (see ``usage``), so only a Claude
    limit with a reset time stops that provider's workers and resumes on its
    own; any other provider's just blocks and names it. Returns what
    autopilot does next, or None outside autopilot."""
    ap = db.get_autopilot(root_of(db, agent.id))
    if not ap:
        return None
    if agent.provider == "claude" and isinstance(until, (int, float)):
        stopped = _pause_provider(db, ap.root_id, agent.provider, until,
                                  "Claude's usage limit was reached")
        return (f"autopilot paused {len(stopped)} {agent.provider} worker(s)"
                + (f" ({', '.join(stopped)})" if stopped else "")
                + " and resumes them on its own once the limit lifts")
    db.update_autopilot(ap.root_id, state="blocked", nudges=0,
                        note=f"The {agent.provider} provider's usage limit was reached. "
                        "Continue when it resets.")
    return "autopilot is blocked and waits for the person to continue it once the limit lifts"


def _pause_provider(db: DB, root_id: str, provider: str, resets_at: float, why: str) -> list[str]:
    from brindle import agents

    stopped = [a for a in active_workers(db, root_id)
               if agents.runs_process(a) and a.provider == provider]
    for a in stopped:
        agents.pause_worker(db, a)
    note = f"{why}. Autopilot paused so work doesn't stall halfway"
    if stopped:
        note += f"; {len(stopped)} {provider} worker(s) stopped until then"
    # A second limit before the reset, even one at the same moment, adds to the workers the first one
    # stopped: each is owed a resume.
    with db.tx():
        ap = db.get_autopilot(root_id)
        if ap is not None and ap.usage_resets_at is not None:   # all go on together, once every limit has lifted
            resets_at = max(resets_at, ap.usage_resets_at)
        owed = [*usage_paused_ids(ap), *(a.id for a in stopped)]
        db.update_autopilot(root_id, state="usage_paused", usage_resets_at=float(resets_at),
                            usage_paused_ids=json.dumps(list(dict.fromkeys(owed))),
                            note=note + ".", nudges=0)
    return [a.id for a in stopped]


def usage_paused_ids(ap) -> list[str]:
    """The workers ``ap``'s session stopped at a usage limit and still owes a resume."""
    try:
        return json.loads(ap.usage_paused_ids or "[]") if ap else []
    except ValueError:
        return []


def usage_resume(db: DB, root_id: str, now: float | None = None) -> str | None:
    """Once the usage window has reset, bring back the workers stopped for it
    and tell the supervisor. Returns what was done, or None if still waiting.
    The record decides, not the state: a goal edit sets autopilot running
    while the workers it stopped are still owed their resume."""
    ap = db.get_autopilot(root_id)
    if ap is None or ap.usage_resets_at is None:
        return None
    now = time.time() if now is None else now
    if now <= ap.usage_resets_at:
        return None
    from brindle import agents

    root = db.get_agent(root_id)
    if root is None or root.status in ("paused", "done") or not agents.is_alive(root):
        return None  # the session itself is stopped: `brindle continue` brings it back
    from brindle import provider_health

    u = usage()
    if u and u["used"] >= provider_health.FULL_PERCENT:
        return None  # the fresh reading says the limit still holds
    ids = set(usage_paused_ids(ap))
    owed = db.get_agents(ids)
    before = {aid: a.status_since for aid, a in owed.items() if a.status == "paused"}
    wanted = {aid for aid, a in owed.items() if a.dismissed_at is None}     # one closed meanwhile stays closed
    resumed = agents.resume(db, root_id, only=wanted) if wanted else []
    with db.tx():
        latest = db.get_autopilot(root_id)
        # Another limit during the resume has its own record. One with the same reset and workers reads
        # alike, but one of them was paused since. One the resume left paused as it was doesn't hold this up.
        if latest is None or latest.usage_resets_at != ap.usage_resets_at or set(usage_paused_ids(latest)) != ids \
                or any(a.status == "paused" and a.status_since != before.get(a.id)
                       for a in db.get_agents(ids).values()):
            return None
        paused = latest.state == "usage_paused"
        db.update_autopilot(root_id, usage_resets_at=None, usage_paused_ids=None,
                            **({"state": "running", "note": None, "nudges": 0} if paused else {}))
    what = (f"resumed {', '.join(a.id for a in resumed)}" if resumed
            else "no workers needed resuming")
    if paused or resumed:
        agents.send_message(db, root_id, "[brindle autopilot] Claude's usage window has reset"
                            f"{', so autopilot is running again' if paused else ''}: {what}.")
    return f"usage reset for {root_id}: {what}"


def usage_sweep(db: DB, now: float | None = None) -> list[str]:
    """One pass over every autopilot session: resume workers stopped at the
    limit once it has reset, and wake completed outside waits.
    Called from the cull sweep."""
    from brindle import agents, identity_lock, login_pause, tmux

    done = []
    for root in db.list_agents():
        if root.mode != "interactive" or root.status in ("paused", "done"):
            continue
        ap = db.get_autopilot(root.id)
        if ap is None:
            continue
        if ap.goal:
            phase_landing(db, root.id, now)
        if ap.state == "running" and ap.goal:
            if ((ap.external_wait or db.outstanding(root.id, WAIT_ENDED_HEAD))
                    and not login_pause.paused(db, root.id) and not proposing(ap)):
                try:
                    message = wait_ended(db, ap, now)
                    if db.outstanding(root.id, WAIT_ENDED_HEAD):
                        identity_lock.ensure(root)
                        if agents.is_alive(root):
                            agents.flush(db, root.id)
                    if message:
                        done.append(message)
                except (agents.AgentError, tmux.TmuxError):
                    # Keep the wait, or its already queued notice, for retry.
                    # Other sessions and the cull sweep's login recovery must run.
                    log.debug("outside wait delivery deferred for %s", root.id, exc_info=True)
        if ap.usage_resets_at is not None:
            line = usage_resume(db, root.id, now)
            if line:
                done.append(line)
    for worker in db.list_agents():
        if worker.mode == "interactive" or worker.status in ("paused", "done") or worker.dismissed_at is not None:
            continue
        if not agents.waiting_state_enabled(db, worker):
            continue
        if db.get_agent_wait(worker.id, kind="declared") or db.outstanding(worker.id, WAIT_ENDED_HEAD):
            sess_root = root_of(db, worker.id)
            if login_pause.paused(db, sess_root):
                continue
            try:
                message = wait_ended(db, worker, now)
                if db.outstanding(worker.id, WAIT_ENDED_HEAD):
                    identity_lock.ensure(worker)
                    if agents.is_alive(worker):
                        agents.flush(db, worker.id)
                if message:
                    done.append(message)
            except (agents.AgentError, tmux.TmuxError):
                log.debug("outside wait delivery deferred for worker %s", worker.id, exc_info=True)
    try:
        agents.check_wait_ceilings(db, now=now)
    except Exception:  # noqa: BLE001
        log.debug("active wait ceiling check failed", exc_info=True)
    return done


# -- the Stop hook -------------------------------------------------------------------


def claim_nudge(db: DB, ap: Autopilot, now: float) -> bool:
    """Spend one Stop reminder from the shared budget, if it is due.

    Open worker items and ordinary goal nudges must both back off and stop
    after the same number of reminders without progress.
    """
    if ap.state == "stalled":
        return False
    if (ap.nudged_at == ap.progress and ap.nudged_time is not None
            and now - ap.nudged_time < NUDGE_BACKOFF):
        return False
    nudges = ap.nudges if ap.nudged_at == ap.progress else 0
    if nudges >= MAX_NUDGES:
        db.update_autopilot(ap.root_id, state="stalled", nudges=0,
                            note=f"no progress after {MAX_NUDGES} reminders to keep going")
        return False
    db.update_autopilot(ap.root_id, nudges=nudges + 1, nudged_at=ap.progress, nudged_time=now)
    return True


def on_stop(db: DB, agent: Agent, payload: dict) -> dict | None:
    """The supervisor is about to stop. Returns a "block" decision telling it
    to keep going, or None to let it stop."""
    ap = db.get_autopilot(agent.id)
    if ap is None or not ap.goal:
        return None
    from brindle import agents, login_pause

    if login_pause.paused(db, agent.id):
        return None  # only the person can renew the login; a nudge would just fail
    if proposing(ap):
        return None  # brindle's own dialog is asking the user to approve checks
    if ap.state not in ("usage_paused", "done"):
        from brindle import open_items

        # Before everything below that waits on someone else: a worker is waiting on this supervisor.
        if block := open_items.stop_block(db, agent):
            return block
    if db.mark(agent.id, CHECK_QUEUED) and (ws := db.get_workspace(agent.workspace_id)) is not None:
        try:
            if run_queued_checks(db, agent.id, ws):
                return None
        except Exception:
            log.exception("couldn't start pending milestone checks for %s", agent.id)
    if ap.state == "auditing":
        try:
            start_audit(db, agent.id, db.get_workspace(agent.workspace_id), from_stop=True)
        except Exception:
            log.exception("couldn't start the completion audit for %s", agent.id)
        ap = db.get_autopilot(agent.id)
        if ap is None or ap.state != "running":
            return None
    elif held(ap):
        now = time.time()
        start = ap.nudged_time or ap.created_at
        if (start is not None and start > 0
                and now - start >= QUESTION_REMINDER_DELAY
                and not db.outstanding(agent.id, QUESTION_REMINDER_HEAD)
                and not _asked_on_card(db, agent.id)):
            db.update_autopilot(agent.id, nudged_time=-now)
            reason = (f"{QUESTION_REMINDER_HEAD}: {ap.question}. "
                      "When they have answered, call need_user(answered=true).")
            return {"decision": "block", "reason": reason}
        return _work_beside_question(db, agent, ap)
    elif ap.state != "running":
        # An open need_user question included (#209): reminding the supervisor
        # of it re-armed on anything that woke the chat, a nudge every ~2 s.
        return None

    ws = db.get_workspace(agent.workspace_id)
    cfg = load_repo_config(ws.repo_root) if ws else RepoConfig()
    ms = db.milestones(agent.id)
    if ms and all(m.status == "passed" for m in ms) and audit_due(ap, cfg, _commit(ws, tracked_only=True)) is None:
        db.update_autopilot(agent.id, state="done")
        return None

    if _waiting_for_card(db, agent.id):
        # Nothing starts beside an offer to plan first: assigned work queues behind it.
        planning = any(ref.startswith("plan_offer:") for ref in _card_waits(db, agent.id))
        return None if planning else _work_beside_question(db, agent, ap)

    if ap.external_wait:
        try:
            wait_ended(db, ap)
        except agents.AgentError:
            log.debug("outside wait completion deferred for %s", agent.id, exc_info=True)
        return None  # the durable inbox notice wakes it, including after a failed delivery
    if checking(ap):
        return None  # the check's result arrives as a message and wakes it up
    working, stalled = split_workers(db, agent.id, screen=True)
    if _will_report(db, working):
        return None  # their results arrive as messages and wake it up
    from brindle import tasks

    if waiting := tasks.waiting_for_room(db, agent.id):
        # Workers queued until the machine has room start on their own, and the
        # start message wakes the supervisor. Not a stall, so no nudge is counted;
        # but once per step it is told which wait on it, so it decides rather than forgets.
        now = time.time()
        if ap.nudged_at == ap.progress and ap.nudged_time is not None and now - ap.nudged_time < NUDGE_BACKOFF:
            return None
        db.update_autopilot(agent.id, nudged_at=ap.progress, nudged_time=now)
        listing = "\n".join(f"- {t.id}: {t.task_text[:80]}" for t in waiting)
        return {"decision": "block", "reason": (
            f"{NUDGE_HEAD}\nThese workers are waiting for room on the machine "
            f"({tasks.load_note(db)}):\n{listing}\nThey start on their own when there's room. "
            "Wait, call start_now(task_id) to start one despite the load, or cancel_task to give it up.")}
    if (db.outstanding(agent.id, NUDGE_HEAD) or db.outstanding(agent.id, WAIT_ENDED_HEAD)
            or db.outstanding(agent.id, QUESTION_REMINDER_HEAD)):
        return None  # (#209) the last reminder is still queued or unread: never pile up another
    if not claim_nudge(db, ap, time.time()):
        return None
    return {"decision": "block", "reason": nudge(db, ap, cfg, working, stalled)}


def _will_report(db: DB, working: list[Agent]) -> bool:
    """Whether one of these workers sends a result that wakes the supervisor. One
    waiting on plan approval waits on the supervisor, and one held on a permission
    ask the person must answer waits on them: it can't stop for those (see nudge)."""
    from brindle import agents, permission_routing

    return any(agents.runs_process(a) for a in working
               if getattr(a, "plan_state", None) != "proposed"
               and permission_routing.waits_on_person(db, a) is None)


def _work_beside_question(db: DB, agent: Agent, ap: Autopilot) -> dict | None:
    """An open question holds only the work that depends on it (need_user), so
    a supervisor stopping on one is sent back once per question while a milestone
    is still open and nothing running will wake it. Which milestone the question
    is about is the supervisor's to say. Once only: a reminder at every stop of a
    waiting chat never ended (#209)."""
    asked = db.mark(agent.id, _ACTIVE_QUESTION) or ap.question or db.mark(agent.id, _CARD_WAIT)
    if (db.mark(agent.id, QUESTION_NUDGED) == asked or ap.external_wait or checking(ap)
            or all(m.status == "passed" for m in db.milestones(agent.id))):
        return None
    from brindle import fair_share, tasks

    working, _ = split_workers(db, agent.id, screen=True)
    if _will_report(db, working) or any(fair_share._runnable(db, t) for t in tasks.waiting_for_room(db, agent.id)):
        return None
    db.set_mark(agent.id, QUESTION_NUDGED, asked)
    return {"decision": "block", "reason": (
        f"[brindle autopilot] Your question to the user is open, but it holds only the work that depends on it.\n"
        f"{progress(db, agent.id)}\n\nCarry on with every milestone that doesn't need the answer. "
        "If they all do, stop: you won't be reminded of this again.")}


def nudge(db: DB, ap: Autopilot, cfg: RepoConfig,
          working: list[Agent], stalled: list[Agent]) -> str:
    from brindle import agents

    # Subagent workers send no message when done; the supervisor records them.
    open_subagents = [a.id for a in working if not agents.runs_process(a)]
    pending = ""
    if open_subagents:
        pending = ("Subagent work not yet recorded: when each of your subagents finishes, call "
                   f"complete_subagent for {', '.join(open_subagents)}.\n\n")
    planning = [a.id for a in working if getattr(a, "plan_state", None) == "proposed"]
    if planning:
        pending += (f"Plans awaiting your approval: {', '.join(planning)}. Read each plan "
                    "(it arrived as a message) and call approve_plan, with feedback and "
                    "approved=false to ask for changes; the worker is waiting on you.\n\n")
    from brindle import permission_routing

    held = [a for a in working if permission_routing.waits_on_person(db, a) is not None]
    if held:
        lines = "\n".join(f"- {a.id}: {agents.pending_permission(db, a.id) or 'a permission request'}"
                          for a in held)
        pending += ("These workers are waiting for the person to answer a permission request and do "
                    f"nothing until they do:\n{lines}\nTell the person exactly what is pending, and plan "
                    "the work that doesn't depend on them meanwhile.\n\n")
    stuck = ""
    if stalled:
        seen = "\n".join(f"- {a.id}: {agents.liveness(db, a, db.get_workspace(a.workspace_id))}"
                         for a in stalled)
        stuck = (
            "These went idle without ever calling report_result and won't be reminded "
            f"again on their own. What brindle sees of each:\n{seen}\nDecide from that: "
            "send_message asking them to report or finish, workspace_diff for the full change, "
            "or remove_workspace if the work is abandoned.\n\n"
        )
    ms = db.milestones(ap.root_id)
    if ms and all(m.status == "passed" for m in ms):
        pending += ("Every milestone's check passes, but the completion audit hasn't approved "
                    "the current commit. Close any gaps it found, commit, and call "
                    "check_milestone: that starts a fresh audit.\n\n")
    return (
        f"{NUDGE_HEAD}\n{progress(db, ap.root_id)}\n\n{pending}{stuck}"
        "Keep going without waiting for the user: plan the next tasks for the first "
        f"unverified milestone and assign workers (at most {cfg.max_agents or 'any number'} "
        "at once), get finished branches reviewed and merged, and call check_milestone. "
        "If you need a decision only the user can make, call need_user with the question, "
        "then ask it. If the next step waits on an outside job, call wait_on with its pid, "
        "an until Unix timestamp, or a completion file path, and a note."
    )


NO_CHECKS = """- This repo has no `checks` in .brindle/config.json, so nothing verifies a
  branch before it merges. Before the first `assign`, call `add_checks` with
  the check command you propose{suggestion}. brindle itself asks the user to
  approve it (and to allow its commands in .claude/settings.local.json) and
  writes what they accept; don't ask them yourself. Then commit
  .brindle/config.json.
"""


PROPOSAL_TTL = 30 * 60   # seconds a check proposal may hold autopilot (see proposing)


SAFE_ALLOW = re.compile(r"[A-Za-z0-9_./ =,@+-]+")   # no wildcard, quote, $, &, redirect or newline
# Programs whose only job is checking code. Exact, case-sensitive matches: anything
# else (wrappers, shells, package runners, interpreters) is refused.
CHECK_PROGRAMS = {"pytest", "ruff", "mypy", "shellcheck", "eslint", "tsc",
                  "flake8", "pyright", "golangci-lint"}
# Toolchains run code through many subcommands (go run, cargo install, ...): only these.
CHECK_SUBCOMMANDS = {"go": {"test", "vet"}, "cargo": {"test", "check", "clippy", "fmt"}}
# Flags allowed on those subcommands; any other flag can name a program to run (-exec, -toolexec, --config ...).
HARMLESS_FLAGS = {"-v", "-q", "-race", "--check", "--all-targets", "--workspace"}
CHECK_MODULES = {"pytest", "mypy", "ruff", "unittest"}   # the only `python -m` targets allowed


def _runs_arbitrary(c: str) -> bool:
    """True unless the command runs a known check program. ``NAME=VALUE`` prefixes
    and paths are refused; ``uv run`` is looked through to the program it runs."""
    argv = c.split()
    if argv[:1] == ["uv"] and argv[1:2] == ["run"]:
        argv = argv[2:]
    if not argv or "=" in argv[0] or argv[0] not in {*CHECK_PROGRAMS, *CHECK_SUBCOMMANDS, "python", "python3"}:
        return True
    if argv[0] in CHECK_SUBCOMMANDS:
        return (argv[1:2] == [] or argv[1] not in CHECK_SUBCOMMANDS[argv[0]]
                or any(a.startswith("-") and a not in HARMLESS_FLAGS for a in argv[2:]))
    if argv[0] in CHECK_PROGRAMS:
        return False
    return argv[1:2] != ["-m"] or argv[2:3] == [] or argv[2] not in CHECK_MODULES


def allow_rules(checks: list[str]) -> tuple[list[str], str | None]:
    """One narrow Bash allow rule per command in ``checks``, or none and why."""
    commands = [c.strip() for check in checks for c in re.split(r"&&|\|\||;|\|", check)]
    unsafe = [c for c in commands if c and (
        not SAFE_ALLOW.fullmatch(c) or _runs_arbitrary(c))]
    if unsafe:
        return [], (f"{unsafe[0]!r} has a wildcard, substitution, redirect or a binary "
                    "that runs arbitrary code")
    return list(dict.fromkeys(f"Bash({c})" for c in commands if c)), None


def propose_checks(db: DB, root_id: str, checks: list[str]) -> tuple[str, list[str]]:
    """Record ``checks`` as awaiting the user's answer in brindle's dialog (no
    nudge meanwhile, see on_stop). Returns the dialog's text and the allow
    rules it offers."""
    rules, refusal = allow_rules(checks)
    db.update_autopilot(root_id, proposal=json.dumps(
        {"checks": checks, "rules": rules, "at": time.time()}))
    text = ("brindle: run these checks on every branch before it merges "
            "(saved to .brindle/config.json)?\n" + "\n".join(f"  {c}" for c in checks))
    if rules:
        text += ("\n\nAlso allow their commands without a permission prompt "
                 "(.claude/settings.local.json):\n" + "\n".join(f"  {r}" for r in rules))
    else:
        text += f"\n\nbrindle won't offer to allow their commands: {refusal}."
    return text, rules


def proposing(ap: Autopilot) -> bool:
    """A check proposal is waiting on the user. One older than PROPOSAL_TTL
    is a dialog whose server died: it no longer holds autopilot."""
    try:
        at = float(json.loads(ap.proposal or "{}").get("at") or 0)
    except (ValueError, TypeError, AttributeError):
        return False
    return time.time() - at < PROPOSAL_TTL


def check_refusals(checks: list[str]) -> str | None:
    """Why ``checks`` can't be added, or None: the first one this platform's
    shell can't run (spawn.check_refusal), for add_checks and its dialog."""
    for check in checks:
        refusal = spawn.check_refusal(check)
        if refusal:
            return f"Not added: the check {refusal}"
    return None


def add_checks(repo_root: str, checks: list[str], allow: bool = False) -> str:
    """Add approved ``checks`` to .brindle/config.json and, with ``allow``, one
    narrow Bash allow rule per command in them to .claude/settings.local.json.
    Writes nothing when one of them is refused (``check_refusals``)."""
    from brindle.config import CONFIG_FILE, _read_json

    refusal = check_refusals(checks)
    if refusal:
        return f"{refusal} Nothing was written."
    root = Path(config_root(repo_root))
    path = root / CONFIG_DIR / CONFIG_FILE
    data = _read_json(path)
    data["checks"] = [*(c for c in data.get("checks") or [] if c not in checks), *checks]
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    text = f"Added {len(checks)} check(s) to {path}."
    if not allow:
        return text
    rules, refusal = allow_rules(checks)
    if refusal:
        return f"{text} Did not allow any commands: {refusal}. The user can add rules themselves."
    settings_path = root / ".claude" / "settings.local.json"
    settings = _read_json(settings_path)
    perms = settings.setdefault("permissions", {})
    allowed = perms.setdefault("allow", [])
    for rule in rules:
        if rule not in allowed:
            allowed.append(rule)
    settings_path.parent.mkdir(parents=True, exist_ok=True)
    settings_path.write_text(json.dumps(settings, indent=2) + "\n", encoding="utf-8")
    return f"{text} Allowed their commands in {settings_path}."


FAST_PATH_GUIDE = """- Fast path (this repo's `fast_path` setting is on): a small request goes
  straight to one worker with `assign(fast_path=true, weight="light" or
  "medium", done_when=<the targeted tests>)`. Small means one area, no design
  decisions, and roughly under 15 minutes of work. `done_when` must name
  the command that proves it. It needs no milestone of its own: brindle adds
  a small-fix row to the session goal, which its merge finishes, so the
  person still sees it. brindle gives the branch one light review and the
  repo's checks, then merges it; don't run the full suite yourself
  afterwards, relay the merged result to the user in one line. The user's word overrides
  your sizing: "fast path" sends a request this way, "full path" (or asking
  for a plan or milestones) sends it through the goal.
"""


def guide(cfg: RepoConfig, repo_root: str | None = None) -> str:
    text = GUIDE.format(max_agents=cfg.max_agents or "any number of")
    if cfg.fast_path:
        text += FAST_PATH_GUIDE
    if repo_root and not cfg.checks:
        from brindle import detect

        found = detect.detect(repo_root).checks
        suggestion = (" (this repo looks like it runs: "
                      + "; ".join(f"`{c}`" for c in found) + ")") if found else ""
        text += NO_CHECKS.format(suggestion=suggestion)
    if pidctl.WINDOWS:
        text += f"- {spawn.CMD_CHECK_NOTE}\n"
    return text


def kickoff(plan: Plan, root_id: str) -> str:
    if plan.refused:
        return KICKOFF_REFUSED.format(root_id=root_id, why=plan.refused)
    return KICKOFF.format(goal=plan.goal, n=len(plan.milestones), root_id=root_id)


GOAL_REMINDER = (
    "[brindle autopilot] This session has no goal yet. Call set_goal now, without asking: "
    "the user's request is the goal, its parts are the milestones, each with a check. "
    "Later requests in this session become new milestones on it."
)


def goal_reminder(db: DB, caller_id: str) -> str | None:
    """What a delegating supervisor is told when its autopilot session has no
    goal yet. Only a session root is reminded: a nested supervisor delegating
    isn't the one that owns the goal."""
    if root_of(db, caller_id) != caller_id:
        return None
    ap = db.get_autopilot(caller_id)
    return GOAL_REMINDER if ap and ap.state == "running" and not ap.goal else None


def worker_goal(prompt: str, done_when: str, branch: str) -> str | None:
    """A worker's first message as a Claude Code ``/goal``: Claude keeps working
    until a small model judges the finish line met. None if too long for one.
    A worker that can't meet it, and has sent its supervisor the question or
    reported what blocks it, is done too: otherwise it asks in its own pane,
    which nobody reads, until Claude Code's stop-hook cap ends the turn."""
    text = (f"/goal Finish line: {done_when.strip()} The work is committed on branch "
            f"`{branch}` and reported with the brindle report_result tool; or, when the finish "
            "line can't be met or needs a decision, the question was sent to the supervisor with "
            f"send_message or what blocks it was reported with report_result.\n\nTask:\n{prompt}")
    return text if len(text) - len("/goal ") <= MAX_GOAL_CHARS else None
