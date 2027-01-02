"""Paths and per-repo configuration.

Repo config lives in ``<repo>/.brindle/config.json`` (committed, shared with the
team) and ``<repo>/.brindle/config.local.json`` (gitignored, personal). Local
keys override shared ones; for command lists, local may instead give
``{"before": [...], "after": [...]}`` to wrap the team's commands.
"""

from __future__ import annotations

import hashlib
import io
import json
import math
import os
import stat
import sys
import tempfile
import threading
import time
import uuid
from contextlib import contextmanager, nullcontext
from contextvars import ContextVar
from copy import deepcopy
from dataclasses import dataclass, field, replace
from functools import lru_cache
from pathlib import Path
from typing import Literal, NamedTuple

from brindle import filelock, pidctl, spawn
from brindle.model_names import canonical
from brindle.routing_rules import RoutingRule, check_structure
from brindle.worker_models import TIER_PREFERENCES

CONFIG_DIR = ".brindle"
CONFIG_FILE = "config.json"
LOCAL_CONFIG_FILE = "config.local.json"
PR_FOOTER = "Built with [brindle](https://getbrindle.io/)"
PR_LOGO = ('<img src="https://github.com/PawDelta/brindle/raw/main/docs/assets/brindle-mark.png" '
           'width="18" height="13" alt="">')

PORT_RANGE_START = 20000
PORT_BLOCK_SIZE = 10


# A home fixed for the context it's set in (pin_home), over the environment's.
_pinned_home: ContextVar[Path | None] = ContextVar("brindle_pinned_home", default=None)


def brindle_home() -> Path:
    pinned = _pinned_home.get()
    if pinned is not None:
        return pinned
    return Path(os.environ.get("BRINDLE_HOME", Path.home() / ".brindle"))


def pin_home(home: Path) -> None:
    """Fix brindle_home() at ``home`` for the rest of the current context: a
    thread running in its own copy of a context (agents.warm_launch_profiles)
    keeps the home it was started for, whatever BRINDLE_HOME says when it
    gets that far."""
    _pinned_home.set(Path(home))


def db_path() -> Path:
    return brindle_home() / "brindle.db"


WORKTREES_DIR = "worktrees"


def worktrees_dir() -> Path:
    """``~/.brindle/worktrees``, where worktrees went before they moved under
    each repo (see ``worktree_root``). Existing ones there keep working."""
    return brindle_home() / WORKTREES_DIR


def worktree_root(repo_root: str | Path, cfg: RepoConfig | None = None) -> Path:
    """Where ``repo_root``'s new worktrees go: ``<repo>/.brindle/worktrees``,
    or the repo's ``worktree_root`` (``~`` expanded; relative to the repo)."""
    configured = (cfg or load_repo_config(repo_root)).worktree_root
    if not configured:
        return Path(repo_root) / CONFIG_DIR / WORKTREES_DIR
    return Path(repo_root) / os.path.expanduser(configured)


def user_profiles_dir() -> Path:
    return brindle_home() / "agents"


def user_config_path() -> Path:
    """``~/.brindle/config.json``: this person's defaults for every repo. A
    repo's own .brindle/config.json and config.local.json override it."""
    return brindle_home() / CONFIG_FILE


WEIGHTS = ("light", "medium", "heavy", "advanced")
ROUTING_KINDS = (*WEIGHTS, "reviewer", "supervisor")   # the kinds of work the app routes and can lock
EFFORTS = ("low", "medium", "high", "xhigh", "max")
KIND_OVERRIDE_FIELDS = ("effort", "instructions")   # what the owner can set per kind, on top of its profile
WEIGHT_ALIASES = {
    "reasoning": "advanced",
    "complex": "advanced",
    "complex reasoning": "advanced",
    "deep": "advanced",
}


def normalize_weight(weight: str | None) -> str | None:
    """Normalize a weight string, resolving aliases like 'reasoning' or 'complex' to 'advanced'."""
    if not weight:
        return None
    w = weight.strip().lower()
    return WEIGHT_ALIASES.get(w, w)


# The first profile of each tier is its baseline; the rest are candidates
# brindle Pro's learner may pick instead when its evidence says they do better.
# Nothing here prefers another provider for its own sake: all-Claude, all-Codex
# or all-Gemini may well be best, and that's the learner's call.
DEFAULT_ROUTING = {tier: list(names) for tier, names in TIER_PREFERENCES.items()}


@dataclass
class RepoConfig:
    setup: list[str] = field(default_factory=list)
    teardown: list[str] = field(default_factory=list)
    copy: list[str] = field(default_factory=list)
    base_branch: str | None = None
    branch_prefix: str = ""
    worktree_root: str | None = None   # where new worktrees go (None: <repo>/.brindle/worktrees; see worktree_root())
    default_agent: str = "developer"
    fetch: bool = True
    auto_update: bool = False          # upgrade the PyPI tool at session start
    # Autopilot and merge gates.
    autopilot: bool = True             # deprecated; the goal driver is always on
    checks: list[str] = field(default_factory=list)  # must pass in a branch before it merges
    sync_checks: list[str] | None = None  # run instead of checks after brindle merges origin into a session branch ([]: none; None: checks)
    scoped_checks: str | None = None   # "off", "infer" or "coverage"; None: not chosen (acts as "infer", see brindle.check_scope.inferred)
    scoped_checks_max_files: int = 40  # a worker branch whose scoped tests exceed this many files runs only its own and namesake tests (0: no cap)
    scoped_checks_max_tests: int = 300  # with a coverage map: at most this many tests run, most specific first (0: no cap)
    pre_pr_full: bool = False          # run every check in full before a PR (for a repo without CI); else scoped to the PR's diff
    review: bool | None = None         # require a reviewer's approval (None: only under autopilot)
    reviewer: str = "review.claude-sonnet.high"  # agent profile that reviews branches
    review_profile: str | None = None  # force request_review's profile (skips automatic selection)
    review_sizing: bool = True        # scoped context and cheaper profiles for small or docs/test-only reviews
    review_small_max_files: int = 5
    review_small_max_lines: int = 200  # additions + deletions; binary changes keep the usual reviewer
    review_risky_paths: list[str] = field(default_factory=lambda: [
        "*auth*", "*permission*", "*daemon*", "*concurr*", "*thread*", "*lock*", "*async*",
    ])
    # Weight -> preferred reviewer profile for a separate review of work of that weight;
    # the pipeline merges only when both approve. Empty: one review (see brindle.pipeline).
    second_review: dict[str, str] = field(default_factory=dict)
    pre_commit: bool = True            # run pre-commit (the framework) over a branch before merging
    max_agents: int = 5                # workers running at once per session; 0 means no cap
    check_timeout: int = 900           # seconds allowed for each check command
    wait_for_room: bool = True         # a new worker or check run waits while the machine is busy; false starts it at once
    room_wait_max: int = 300           # seconds a worker waits for room before its supervisor is told once (it never starts early)
    check_concurrency: int = 4         # check runs at once on this machine, across branches; the rest queue (0, or more than the host's pool: the host's shared pool)
    recheck: str = "touched"           # after a merge, re-run passed milestones whose tests use the changed files (capped); "merge": all of them
    usage_limit: int = 100             # legacy routing setting kept for config compatibility
    limit_headroom: float = 0          # legacy routing setting kept for config compatibility
    limit_cooldown_minutes: int | None = None  # how long a provider that hit its limit counts as unavailable (default 300 for Antigravity)
    graphify: bool | None = None       # point agents at graphify-out/graph.json (None: if it's there)
    graphify_auto_refresh: bool = True  # rebuild untracked code maps automatically; queries work when false
    stale_after: int = 30              # minutes before an idle, reported worker is closed; 0: never
    stall_alert_after: int = 10        # minutes a piped branch may sit with nothing working on it before the supervisor is told; 0: never
    long_command_alert_after: int = 1200  # seconds one shell command may run in a worker's pane before its supervisor is told (once); 0: never
    waiting_state: bool = True         # first-class agent waiting state (background_tasks and worker wait_on)
    wait_ceiling_minutes: int = 60     # minutes before a single safety-net note goes to the parent while waiting
    idle_supervisor_days: float = 3   # days without input before an idle supervisor is stopped (resumable); 0: never
    superseded_after: float = 6        # hours without activity before a worker whose work already landed is stopped; 0: never
    pipeline: bool = True              # brindle reviews and merges reported branches itself (brindle.pipeline)
    review_start_delay: int = 60       # seconds before recovering a reported branch with no review in progress
    goal_audit: bool = True            # an adversarial reviewer checks a finished goal against the original request before it counts as reached
    # A small request goes straight to one light/medium worker: no goal, milestones
    # or completion audit; one light review and the checks, then the merge (assign(fast_path=true)).
    fast_path: bool = True
    # brindle lands each completed goal phase itself (pushes the session branch, opens or
    # updates its PR) only when this is on. See autopilot.phase_landing.
    phase_prs: bool = False
    # The supervisor works from a compact goal state brindle keeps (brindle.supervisor_state):
    # Automatic restarts require an enterprise admin's dangerous org-policy opt-in.
    supervisor_state: bool = True
    # Off by default: restarts hurt long sessions. Only org policy can enable them.
    supervisor_restart_tokens: int = 0  # legacy config key
    # Cheaper agent start: a worker's or reviewer's stable brief (role prompt, rule packs,
    # repo brief) leads its prompt and the per-task text follows; reviewers and light
    # workers get only the brindle tools their role uses and the 5-minute prompt cache.
    prompt_cache_prefix: bool = True
    review_rounds: int = 2            # suggested fix-round cap; notify the supervisor once, then keep fixing
    review_stall_stop: bool = True     # past the cap, hand repeated findings to the supervisor
    # Retry a failed heavy task once on dev.claude-opus (Opus) before asking the supervisor.
    # None: on, except where the worker runs on a cloud account (Bedrock, Vertex, Foundry),
    # which may not have Fable; true or false forces it (see brindle.pipeline.fable_enabled).
    fable_escalation: bool | None = None
    merge_into: str | None = None      # branch worker branches are cut from and merge into (None: the supervisor's / default branch)
    auto_merge_default_branch: bool = False  # let the pipeline merge into the repo's default branch on its own
    auto_merge_session_prs: bool = True  # merge open session PRs once the forge reports green CI and no conflicts
    delegation: str = "balanced"      # how readily a supervisor hands work to workers: "conservative" (save tokens), "balanced" or "fast" (save time)
    max_weight: str | None = None      # ceiling for weight routing: "light", "medium", "heavy", "advanced", or None (unlimited)
    plan_first: bool = False           # workers propose a plan and wait for approval before editing
    # "on": brindle answers agents' permission requests by its rules (see
    # brindle.permissions). Unset, see _default_permission_policy.
    permission_policy: str = "off"
    # Where that came from: "repo" (either of its files), "user" (the person's
    # own file) or "default" (nobody set it, so nobody chose it).
    permission_policy_source: str = "default"
    # Seconds brindle's permission hook holds a request left to the person for
    # the app's answer (brindle.agents._hold_for_app): a day, so in practice
    # until the person answers it, sends it to the terminal, or the agent is
    # closed. By provider:
    #   Claude Code  PermissionRequest hook; timeout written as this + 30s (docs:
    #                600s default, no maximum). Its own prompt shows meanwhile
    #                (seen in 2.1.304), except for an Agent-tool subagent's request,
    #                where it comes once the hook returns nothing (seen in 2.1.318);
    #                on timeout that prompt is what's left.
    #   Codex        PermissionRequest hook (permission_policy on, hook trusted);
    #                timeout codex_hook.TIMEOUT, a day + 30s (Codex caps only
    #                SessionEnd hooks), so a longer hold is cut to fit. Whether
    #                its prompt shows meanwhile: not seen yet.
    #   Antigravity  PreToolUse hook under agy_approvals "brindle" only; timeout
    #                written as this + 30s (agy documents no maximum; unverified).
    #                No prompt of its own: on timeout the call is refused. Under
    #                "prompt", agy ignores a hook's allow: answered in its pane.
    #   OpenCode     its plugin can only deny, never allow: answered in its pane.
    #   Native       brindle's own loop: no timeout but this; no prompt of its
    #                own, so on timeout the call is refused.
    permission_hold_seconds: int = 86400
    # Seconds of that hold a worker's ask (one no person-only rule makes) waits on
    # its supervisor's answer before the person sees it (brindle.permission_routing).
    permission_supervisor_hold_seconds: int = 120
    # Seconds a native worker's request waits on the person's answer in the app
    # (brindle.native.asks) before it goes to the Inbox card, with the supervisor
    # told; 0 sends it there at once.
    native_permission_wait_seconds: int = 300
    # "brindle": agy agents run with --dangerously-skip-permissions and
    # brindle's hook allows or denies every call (see brindle.antigravity).
    # "prompt": agy asks as usual. None (unset): "brindle" for agents brindle
    # runs and for an interactive one with the policy on and the Autonomous
    # preset, "prompt" for any other interactive one, where a person answers.
    agy_approvals: str | None = None
    # A task whose files overlap a running one: "block", "warn" or "queue" (wait
    # for it to merge). None: block within a session, queue behind another session's.
    overlap: str | None = None
    # What counts as an overlap: "hunk" (default: a shared file only when the
    # regions the tasks declare, "path:120-180", or the hunks the running one
    # has changed, meet) or "file" (any shared file).
    overlap_granularity: str | None = "hunk"
    coordinator: bool | None = None    # None: on when the plan includes it; False: off, including after coordinator stop
    # Paths/globs whose merge conflicts brindle never hands to a worker to
    # resolve (migrations, lockfiles, generated code): they go to the person.
    protected_paths: list[str] = field(default_factory=list)
    # Names of processes (as Linux shows them, or argv[0]'s basename) whose
    # folder may be unreadable but which never run in a project, so they don't
    # keep a worktree from removal (see brindle.procs.cwds).
    live_check_ignore: list[str] = field(default_factory=list)
    # Worktree pool: pre-built worktrees (checked out, files copied, setup run)
    # that `create` claims instead of doing that work live. None here means
    # "not set"; load_repo_config resolves it to 1 if the repo has `setup`
    # commands (worth pre-building) or 0 otherwise (a bare `worktree add` is
    # already fast). 0 disables the pool.
    pool_size: int | None = None
    add_dirs: list[str] = field(default_factory=list)
    # Directories outside the worktree that workers may read (not write), e.g. a
    # gitignored results/ folder in the main checkout.
    worker_extra_read_dirs: list[str] = field(default_factory=list)
    # Per-worktree Docker services (brindle Pro): [{"name", "preset"?, "image"?, "port"?, "env"?}]
    # -- see brindle.services.
    services: list[dict] = field(default_factory=list)
    # Start Ollama in the background when a native profile points at it on
    # this machine and it isn't running, and preload the models (see
    # brindle.native.serve). On by default, and only ever does anything for a
    # native profile pointing at Ollama on a loopback address; the server
    # brindle started is stopped again when the last session closes. Set
    # false to never start or preload one.
    local_models: bool = True
    local_runtime: bool | None = None
    local_runtime_context_tokens: int | None = None
    local_runtime_parallel: int = 1
    delete_merged_branches: bool = True  # removing a worktree deletes its branch once fully merged into its base
    shared_cargo_target: bool = True   # worktrees share one CARGO_TARGET_DIR per repo (see brindle.build_caches)
    delete_pushed_branches: bool = False  # delete the origin branch brindle pushed once its PR merged
    min_free_disk_gb: float = 10.0     # a new worker or check run waits for disk below this much free (0: never)
    pr_footer: bool = True             # `brindle pr` ends the PR body with one "built with brindle" line
    sidebar: str = "left"              # where the dashboard sits: "left" of the chat or "bottom" (always left on Windows)
    # Standing rules for the supervisor ("fix review findings without asking", ...):
    # ~/.brindle/config.json's, then the repo's, then config.local.json's, all kept.
    rules: list[str] = field(default_factory=list)
    learning: str = "auto"             # "auto" (brindle Pro's cloud learner when entitled, else off), "cloud" or "off"; hosted only, anything else is off (see brindle.learning)
    learning_candidates: list[str] = field(default_factory=list)  # profiles the learner may pick from
    # Learned rules (brindle Pro; see brindle.learned_rules): how many tasks a review
    # finding must recur in before a rule is suggested, and the profile that groups
    # findings (None: a local model that answers, else the cheapest Claude model).
    learned_rules_repeats: int = 3
    learned_rules_profile: str | None = None
    # Which installed plugin to use per group ("events", "policy", "account"), or "off";
    # unset: the only one installed, if exactly one (see brindle.plugins).
    plugins: dict[str, str] = field(default_factory=dict)
    message_delivery: str = "pull"     # agent messages to an interactive supervisor: "pull" (a notice, then read_messages) or "push" (the text itself)
    # Air-gap mode (brindle Enterprise; see brindle.airgap): no outbound traffic, local models only.
    airgap: bool = False
    # Weight routing: task weight -> profiles to try, in order (see autopilot.choose_profile).
    routing: dict[str, list[str]] = field(default_factory=lambda: {k: list(v) for k, v in DEFAULT_ROUTING.items()})
    # Per agent and weight, an explicit model order over the shared routing table.
    agent_models: dict[str, dict[str, list[str]]] = field(default_factory=dict)
    # Derived on load: keep legacy sizing/learning until the reviewer opts into a size table.
    reviewer_models_inherited: bool = False
    # The automatic default and a deliberately selected default have the same name.
    reviewer_configured: bool = False
    fable_for_design_only: bool = True
    # Effective tier's origin for doctor and routing-skip diagnostics; not a setting.
    routing_sources: dict[str, str] = field(default_factory=lambda: {k: "DEFAULT_ROUTING" for k in WEIGHTS})
    exclude_providers: list[str] = field(default_factory=list)  # providers brindle never picks by itself; the person can still switch a session to one
    skip_unrunnable: bool = True  # skip models the active provider account cannot run
    make_it_last: bool = True  # use quota forecasts to prefer models for new assignments
    # Kind of work -> whether hosted learning may never override it. Per kind, so a scope can
    # unlock one a lower scope locked and a write to one kind leaves the others as they are.
    routing_locked: dict[str, bool] = field(default_factory=dict)
    routing_rules: dict[str, RoutingRule] | Literal[False] = field(default_factory=dict)
    # Derived on load, for the "What's changed" notice: kind -> (the saved list or lock that
    # loading converted, the rule it became or None for automatic selection). Not a setting.
    migrated_lists: dict[str, tuple[list[str], RoutingRule | None]] = field(default_factory=dict)
    # Kind of work -> {"effort", "instructions"} applied to whatever runs that kind at launch,
    # merged per kind and field: user, then repo, then config.local.json.
    routing_overrides: dict[str, dict[str, str]] = field(default_factory=dict)
    reviewer_fallbacks: list[str] = field(default_factory=list)   # reviewer profiles to try, in order, when the reviewer can't run
    supervisor_profile: str | None = None      # the profile whose provider the supervisor runs on (None: the supervisor profile's own)
    supervisor_fallbacks: list[str] = field(default_factory=list)  # tried in order when that provider can't run it
    # Model prices in $/MTok that add to or override brindle's built-in ones (see brindle.pricing):
    # {"model": {"input", "output", "cache_write"?, "cache_read"?}}, merged per model: user, then repo, then config.local.json.
    pricing: dict[str, dict] = field(default_factory=dict)
    # Dollar budgets (brindle Pro; see brindle.budget): {"task_usd", "goal_usd", "month_usd", "stop"?},
    # merged per key: user, then repo, then config.local.json.
    budget: dict = field(default_factory=dict)
    # Environment variables (names or globs) an agent's pane may inherit on top of
    # brindle's built-in allowlist (secrets.env_allowed), from the person's file,
    # the repo's and config.local.json, all kept. A secret-looking name never passes.
    agent_env: list[str] = field(default_factory=list)
    # "report": a pane keeps the variables off the allowlist, and each launch logs
    # their names (see agent_env_report, `brindle doctor`); "enforce": they're dropped.
    # Secret-looking names are dropped in either mode.
    agent_env_mode: str = "report"

    def reviewer_is_explicit(self) -> bool:
        return self.reviewer_configured or self.reviewer != "review.claude-sonnet.high"

    def allowing(self, provider: str | None) -> RepoConfig:
        """This config without ``provider``'s exclusion, for a session the person
        switched to it while it was excluded (session_switch.excluded_choice)."""
        if provider not in self.exclude_providers:
            return self
        return replace(self, exclude_providers=[p for p in self.exclude_providers if p != provider])

    def routing_allows(self, name: str, design_heavy: bool = False, *, standing_fable: bool = False) -> bool:
        """Explicit profile choices bypass this automatic-routing restriction."""
        return not self.fable_for_design_only or canonical(name) != "dev.claude-fable" or design_heavy or standing_fable


def _merge_commands(shared: list[str], local: object) -> list[str]:
    if isinstance(local, list):
        return [str(c) for c in local]
    if isinstance(local, dict):
        return [*local.get("before", []), *shared, *local.get("after", [])]
    return shared


class FileRevision(NamedTuple):
    device: int
    inode: int
    mode: int
    size: int
    modified_ns: int
    changed_ns: int


def file_revision(path: Path | int) -> FileRevision:
    st = os.fstat(path) if isinstance(path, int) else path.stat()
    changed = st.st_ctime_ns
    if sys.platform == "win32":
        # From Python 3.12, ctime is the creation time for a path but the last
        # change for an open file, so the two would never match.
        changed = getattr(st, "st_birthtime_ns", changed)
    return FileRevision(st.st_dev, st.st_ino, st.st_mode, st.st_size, st.st_mtime_ns, changed)


def open_now(name: str, flags: int) -> int:
    """An ``opener`` that never waits. Windows has no filesystem FIFOs. On POSIX
    this covers a FIFO swapped into place after the path was checked."""
    return os.open(name, flags | getattr(os, "O_NONBLOCK", 0))


def read_at_revision(path: Path, revision: FileRevision | None) -> str | None:
    """The text of ``path``, for a cache keyed by ``revision``: raises unless the
    file opened, and the path afterwards, are still that revision. None when
    what was opened isn't a regular file."""
    with io.open(path, encoding="utf-8", opener=open_now) as source:
        opened = file_revision(source.fileno())
        if revision is not None and opened != revision:
            raise OSError("file changed while opening")
        if not stat.S_ISREG(opened.mode):
            return None
        text = source.read()
    if revision is not None and file_revision(path) != revision:
        raise OSError("file changed while reading")
    return text


@lru_cache(maxsize=32)
def _settings_at_revision(path: Path, revision: FileRevision | None) -> dict:
    text = read_at_revision(path, revision)
    return {} if text is None else _parse_settings(path, text)


def _read_json(path: Path, text: str | None = None) -> dict:
    if text is not None:
        return _parse_settings(path, text)
    if _repo_config_reads.get() is not None:
        try:
            revision = file_revision(path)
            if stat.S_ISREG(revision.mode):
                return deepcopy(_settings_at_revision(path, revision))
        except OSError:
            pass
    if not path.is_file():
        return {}
    return _settings_at_revision.__wrapped__(path, None)


def _parse_settings(path: Path, text: str) -> dict:
    try:
        data = json.loads(text)
    except json.JSONDecodeError as e:
        raise ValueError(f"{path}: invalid JSON ({e})") from e
    if not isinstance(data, dict):
        raise ValueError(f"{path}: expected a JSON object")
    return data


def _read_shared(root: Path, branch: str | None) -> dict:
    """The shared config as committed on ``branch`` (the branch a session's
    workers are cut from and merge into), not whatever the checkout at
    ``root`` has checked out; the working tree's file when there's no
    branch or it isn't committed there."""
    path = root / CONFIG_DIR / CONFIG_FILE
    if branch:
        spec = f"{branch}:{CONFIG_DIR}/{CONFIG_FILE}"
        text = _committed_text(root, branch)
        if text is not None:
            return _read_json(Path(spec), text)
    return _read_json(path)


# The committed config text per (repo, commit sha): a commit's content never
# changes, so a new commit on the branch is simply a new key. Bounded LRU,
# process-local, locked. None records "no config committed there".
_COMMITTED: dict[tuple[str, str], str | None] = {}
_COMMITTED_MAX = 256
_COMMITTED_LOCK = threading.Lock()


def _branch_sha(root: Path, branch: str) -> str | None:
    """The commit ``branch`` names, read from the git files as git would
    resolve the name (``status_cache._short_ref``), with no git run: the
    cull reads a session's config every minute. None when it can't be read
    that way (a tag, which may need peeling; a sha; reftable), then git says."""
    from brindle import status_cache

    try:
        private = status_cache._worktree_gitdir(root)
        found = status_cache._short_ref(private, status_cache._common_gitdir(private), branch)
    except (OSError, ValueError, IndexError):
        return None
    if found is None or not found[0].startswith(("refs/heads/", "refs/remotes/")):
        return None
    return found[1]


def _committed_text(root: Path, branch: str) -> str | None:
    sha = _branch_sha(root, branch)
    if sha is None:
        try:
            rev = spawn.read(["git", "rev-parse", "--verify", "--quiet", f"{branch}^{{commit}}"], cwd=root)
        except OSError:
            return None
        sha = rev.stdout.strip()
        if rev.returncode != 0 or not sha:
            return None
    key = (str(root), sha)
    with _COMMITTED_LOCK:
        if key in _COMMITTED:
            text = _COMMITTED.pop(key)
            _COMMITTED[key] = text    # most recently used last
            return text
    try:
        proc = spawn.read(["git", "show", f"{sha}:{CONFIG_DIR}/{CONFIG_FILE}"], cwd=root)
    except OSError:
        return None
    text = proc.stdout if proc.returncode == 0 else None
    with _COMMITTED_LOCK:
        _COMMITTED[key] = text
        while len(_COMMITTED) > _COMMITTED_MAX:
            _COMMITTED.pop(next(iter(_COMMITTED)))
    return text


def workspace_config(ws, *, session: bool = False) -> RepoConfig:
    """``load_repo_config`` for workspace ``ws``, reading the shared file
    from its base branch (see ``_read_shared``). A session's own workspace
    (``session``) reads its own branch; its workers' base is that branch."""
    return load_repo_config(ws.repo_root, branch=_workspace_branch(ws, session))


def _workspace_branch(ws, session: bool) -> str | None:
    return ws.branch if session and ws.kind == "worktree" else ws.base_branch


def confirmed_airgap(ws, *, session: bool = False) -> bool:
    """Whether the config ``workspace_config`` reads, or the checkout's, turns air-gap
    mode on. For a check that must not take "couldn't tell" for off: it raises when a
    file or the branch's commit can't be read, where the others fall back."""
    if load_repo_config(ws.repo_root).airgap:
        return True
    branch = _workspace_branch(ws, session)
    if not branch:
        return False
    root = config_root(ws.repo_root)

    def read(*args: str) -> str:
        proc = spawn.read(["git", *args], cwd=root)
        if proc.returncode != 0:
            raise OSError(f"git {args[0]} failed")
        return proc.stdout

    path = f"{CONFIG_DIR}/{CONFIG_FILE}"
    sha = read("rev-parse", "--verify", f"{branch}^{{commit}}").strip()
    if not read("ls-tree", sha, "--", path).strip():    # none committed there
        return False
    on = bool(_read_json(Path(path), read("show", f"{sha}:{path}")).get("airgap"))
    if on:    # as load_repo_config does: it holds for the rest of the process
        from brindle import airgap

        airgap.arm()
    return on


def config_root(path: str | Path) -> Path:
    """The directory whose ``.brindle`` applies to ``path``: ``path`` itself when
    it has one, else (for a linked git worktree, where the git-ignored config
    isn't checked out) the main worktree found via ``git rev-parse
    --git-common-dir`` (read from the ``.git`` file, so no git process runs)."""
    path = Path(path)
    if (path / CONFIG_DIR).is_dir():
        return path
    main = linked_main(path)
    return main if main is not None and (main / CONFIG_DIR).is_dir() else path


def linked_main(path: str | Path) -> Path | None:
    """The main checkout of the linked worktree at ``path``, or None when
    ``path`` isn't one. A linked worktree's ``.git`` is a file saying
    ``gitdir: <main>/.git/worktrees/<name>``, and that folder's ``commondir``
    names ``<main>/.git`` (relative to it), so no git process runs."""
    path = Path(path)
    try:
        gitdir = path / (path / ".git").read_text(encoding="utf-8").split("gitdir:", 1)[1].strip()
        common = (gitdir / (gitdir / "commondir").read_text(encoding="utf-8").strip()).resolve()
    except (OSError, IndexError):  # no .git file, or not a worktree's gitdir
        return None
    return common.parent if common.name == ".git" else None


# ~/.brindle/config.json: taking the recommended preset records the policy here
# rather than as ``permission_policy``, because it isn't the person's choice of
# the switch: an explicit value always beats it.
POLICY_DEFAULT_KEY = "permission_policy_default"


def _default_permission_policy(user: dict) -> str:
    """The permission policy when nobody set ``permission_policy``: "on", on
    every plan and whatever the license says, for new installs and earlier ones
    alike, so no one's agents are left to ask about everything. Reading no license
    means an air-gapped or broken one gets the same rules: they're checked here,
    from local files, and only ever add denies and asks to what would run anyway.
    The test suite's homes opt out, so a test says when it wants the policy."""
    if user.get(POLICY_DEFAULT_KEY) == "on":
        return "on"
    return "off" if os.environ.get("BRINDLE_POLICY_DEFAULT_OFF") else "on"


CHECK_RAM_GB = 2        # RAM budgeted per concurrent check run
CHECK_CONCURRENCY_CAP = 6


def _memory_gb() -> float:
    """Physical RAM in GiB, or 0.0 when it can't be told."""
    try:
        if pidctl.WINDOWS:     # which has no os.sysconf
            return windows_memory()[0] / 2**30
        return os.sysconf("SC_PAGE_SIZE") * os.sysconf("SC_PHYS_PAGES") / 2**30
    except (ValueError, OSError):
        return 0.0


def windows_memory() -> tuple[int, int]:
    """Windows' physical RAM and how much of it is available, in bytes."""
    import ctypes
    from ctypes import wintypes

    class Status(ctypes.Structure):     # MEMORYSTATUSEX
        _fields_ = [("dwLength", wintypes.DWORD), ("load", wintypes.DWORD),
                    *[(name, ctypes.c_ulonglong) for name in
                      ("total", "free", "total_page", "free_page", "total_virtual", "free_virtual", "extended")]]

    status = Status(dwLength=ctypes.sizeof(Status))
    if not ctypes.WinDLL("kernel32", use_last_error=True).GlobalMemoryStatusEx(ctypes.byref(status)):  # type: ignore[attr-defined]
        raise OSError("cannot read physical memory")
    return status.total, status.free


def check_xdist_workers(slots: int) -> int:
    """pytest-xdist workers each of ``slots`` concurrent checks may start, so
    that all the slots together stay within the logical cores."""
    return max(1, (os.cpu_count() or 1) // max(1, slots))


def host_check_concurrency() -> int:
    """Check runs at once when the repo doesn't say: half the logical cores and
    RAM for ``CHECK_RAM_GB`` per run, never below 2 or above the cap (#169).
    Each run's xdist workers are capped by ``check_xdist_workers``, so the
    slots share the cores instead of each taking all of them."""
    cores = os.cpu_count() or 1
    by_ram = int(_memory_gb() // CHECK_RAM_GB)
    return max(2, min(cores // 2, by_ram, CHECK_CONCURRENCY_CAP))


def locked_kinds(found: object) -> dict[str, bool]:
    """A ``routing_locked`` setting as {kind: locked}: a {kind: bool} map, or a
    list of locked kinds."""
    if isinstance(found, dict):
        return {k: v for k, v in found.items() if k in ROUTING_KINDS and isinstance(v, bool)}
    if isinstance(found, list):
        return {k: True for k in found if k in ROUTING_KINDS}
    return {}


def kind_overrides(found: object) -> dict[str, dict[str, str]]:
    """A ``routing_overrides`` setting as {kind: {effort?, instructions?}}, keeping only what is valid."""
    out: dict[str, dict[str, str]] = {}
    for kind, spec in (found.items() if isinstance(found, dict) else ()):
        if kind in ROUTING_KINDS and isinstance(spec, dict):
            kept = {k: v for k, v in spec.items() if k in KIND_OVERRIDE_FIELDS and isinstance(v, str) and v.strip()
                    and (k != "effort" or v in EFFORTS)}   # a hand-edited file can't pass anything else to the CLI
            if kept:
                out[kind] = kept
    return out


_repo_config_reads: ContextVar[dict | None] = ContextVar("repo_config_reads", default=None)


@contextmanager
def reading_repo_config():
    """Share resolved config among read-only consumers of a settings preview."""
    if _repo_config_reads.get() is not None:
        yield
        return
    token = _repo_config_reads.set({})
    try:
        yield
    finally:
        _repo_config_reads.reset(token)


def load_repo_config(repo_root: str | Path, *, user_only: bool = False, branch: str | None = None,
                     include_local: bool = True) -> RepoConfig:
    """The settings for ``repo_root``: its local file over its shared one over
    the person's ~/.brindle/config.json. ``user_only``: the person's file
    alone, as every repo starts from it (the app's Agents tab). ``branch``:
    read the shared file as committed there (see ``_read_shared``).
    ``include_local=False`` reads through the shared layer for a shared edit."""
    reads = _repo_config_reads.get()
    if reads is None:
        return _load_repo_config(repo_root, user_only=user_only, branch=branch, include_local=include_local)
    key = str(repo_root), user_only, branch, include_local
    if key not in reads:
        reads[key] = _load_repo_config(repo_root, user_only=user_only, branch=branch, include_local=include_local)
    return reads[key]


def _load_repo_config(repo_root: str | Path, *, user_only: bool, branch: str | None,
                      include_local: bool) -> RepoConfig:
    base = config_root(repo_root) / CONFIG_DIR
    shared = {} if user_only else _read_shared(base.parent, branch)
    local = _read_json(base / LOCAL_CONFIG_FILE) if include_local and not user_only else {}
    user = user_settings()

    cfg = RepoConfig()
    for key in ("setup", "teardown", "copy", "checks", "add_dirs", "worker_extra_read_dirs", "protected_paths",
                "live_check_ignore"):
        merged = _merge_commands(list(shared.get(key, [])), local.get(key))
        setattr(cfg, key, merged)
    for key in ("base_branch", "branch_prefix", "worktree_root", "default_agent", "fetch", "auto_update", "review",
                "reviewer", "review_profile", "pre_commit", "max_agents", "check_timeout",
                "review_sizing", "review_small_max_files", "review_small_max_lines", "review_risky_paths",
                "check_concurrency", "recheck", "wait_for_room", "room_wait_max", "min_free_disk_gb", "delete_pushed_branches",
                "usage_limit", "limit_headroom", "pool_size", "graphify", "graphify_auto_refresh", "stale_after", "stall_alert_after", "pipeline",
                "long_command_alert_after", "waiting_state", "wait_ceiling_minutes",
                "idle_supervisor_days", "superseded_after",
                "review_rounds", "review_stall_stop", "review_start_delay", "fable_escalation", "fable_for_design_only", "goal_audit", "fast_path", "phase_prs",
                "supervisor_state", "supervisor_restart_tokens", "prompt_cache_prefix", "overlap",
                "overlap_granularity", "coordinator", "local_models", "merge_into",
                "local_runtime", "local_runtime_context_tokens", "local_runtime_parallel",
                "auto_merge_default_branch", "auto_merge_session_prs", "delete_merged_branches", "shared_cargo_target", "delegation", "max_weight", "sidebar", "pr_footer", "plan_first", "learning",
                "learning_candidates", "limit_cooldown_minutes", "message_delivery", "permission_policy",
                "permission_hold_seconds", "permission_supervisor_hold_seconds",
                "native_permission_wait_seconds", "agy_approvals",
                "learned_rules_repeats", "learned_rules_profile", "exclude_providers", "skip_unrunnable", "make_it_last",
                "reviewer_fallbacks", "supervisor_profile", "supervisor_fallbacks", "scoped_checks",
                "scoped_checks_max_files", "scoped_checks_max_tests", "pre_pr_full", "agent_env_mode"):
        for source in (local, shared, user):
            if key in source:
                setattr(cfg, key, source[key])
                break
    cfg.reviewer_configured = any("reviewer" in source for source in (local, shared, user))
    # Profile ids in the config may be old built-in ids: read them as their current ids.
    from brindle.profiles import current_name

    def current(n: str) -> str:
        return current_name(n, None if user_only else str(repo_root))

    for key in ("default_agent", "reviewer", "review_profile"):
        if isinstance(getattr(cfg, key, None), str):
            setattr(cfg, key, current(getattr(cfg, key)))
    cfg.learning_candidates = [current(n) for n in cfg.learning_candidates if isinstance(n, str)]
    sync_checks = local["sync_checks"] if "sync_checks" in local else shared.get("sync_checks")
    if isinstance(sync_checks, list):
        cfg.sync_checks = [str(c) for c in sync_checks]
    rules: list[str] = []
    for source in (user, shared, local):
        found = source.get("rules")
        for rule in found if isinstance(found, list) else []:
            if isinstance(rule, str) and rule.strip() and rule.strip() not in rules:
                rules.append(rule.strip())
    cfg.rules = rules
    cfg.agent_env = []
    for source in (user, shared, local):
        found = source.get("agent_env")
        for name in found if isinstance(found, list) else []:
            if isinstance(name, str) and name.strip() and name.strip() not in cfg.agent_env:
                cfg.agent_env.append(name.strip())
    if not any("check_concurrency" in source for source in (local, shared, user)):
        cfg.check_concurrency = host_check_concurrency()
    if "permission_policy" in local or "permission_policy" in shared:
        cfg.permission_policy_source = "repo"
    elif "permission_policy" in user:
        cfg.permission_policy_source = "user"
    else:
        cfg.permission_policy = _default_permission_policy(user)
    services = local["services"] if "services" in local else shared.get("services")
    if isinstance(services, list):
        cfg.services = [s for s in services if isinstance(s, dict)]
    for source in (shared, local):  # per group, so a repo can override one and keep the rest
        plugins = source.get("plugins")
        if isinstance(plugins, dict):
            for group, name in plugins.items():
                if isinstance(group, str) and isinstance(name, str):
                    cfg.plugins[group] = name
    for source, path in ((user, user_config_path()), (shared, base / CONFIG_FILE),
                         (local, base / LOCAL_CONFIG_FILE)):  # per tier, keeping the other tiers
        routing = source.get("routing")
        locks = locked_kinds(source.get("routing_locked"))
        cfg.routing_locked.update(locks)
        changed = set(locks)
        listed: set[str] = set()
        if isinstance(routing, dict):
            for tier, names in routing.items():
                norm_tier = normalize_weight(tier)
                if norm_tier in WEIGHTS and isinstance(names, list):
                    cfg.routing[norm_tier] = [current(n) for n in names if isinstance(n, str)]
                    cfg.routing_sources[norm_tier] = str(path)
                    changed.add(norm_tier)
                    listed.add(norm_tier)
        agent_models = source.get("agent_models")
        if isinstance(agent_models, dict):
            for agent, tiers in agent_models.items():
                if not isinstance(agent, str) or not isinstance(tiers, dict):
                    continue
                if not tiers:
                    cfg.agent_models[current(agent)] = {}
                for tier, names in tiers.items():
                    norm_tier = normalize_weight(tier)
                    if norm_tier in WEIGHTS and isinstance(names, list):
                        cfg.agent_models.setdefault(current(agent), {})[norm_tier] = [
                            current(n) for n in names if isinstance(n, str)]
        rules_by_size = source.get("routing_rules")
        if "routing_rules" in source and rules_by_size is not False and not isinstance(rules_by_size, dict):
            raise ValueError(f"{path}: routing_rules must be an object or false")
        if rules_by_size is False:
            cfg.routing_rules = False
            continue
        if cfg.routing_rules is False:
            if not isinstance(rules_by_size, dict):
                continue
            cfg.routing_rules = {}
        # Interpret legacy settings in their own scope. A saved rule (including
        # an explicit clear) wins there; the old lists stay available for rollback.
        for size in changed:
            names = cfg.routing.get(size, [])
            if size == "reviewer":
                names = [cfg.reviewer, *cfg.reviewer_fallbacks]
            names = list(dict.fromkeys(names))
            migrated: RoutingRule | None = None
            if names and cfg.routing_locked.get(size):
                migrated = {"always": names[0]}
                if len(names) > 1:
                    migrated["if_busy"] = names[1]
                if len(names) > 2:
                    migrated["then"] = names[2:]
                cfg.routing_rules[size] = migrated
            else:
                cfg.routing_rules.pop(size, None)
            if names and (size in listed or cfg.routing_locked.get(size)):
                cfg.migrated_lists[size] = (names, migrated)
            else:    # a higher scope unlocked it: the lower scope's rule isn't in effect
                cfg.migrated_lists.pop(size, None)
        if isinstance(rules_by_size, dict):
            for size, rule in rules_by_size.items():
                try:
                    check_structure(size, rule)
                except ValueError as exc:
                    raise ValueError(f"{path}: routing_rules.{size}: {exc}") from exc
                cfg.routing_rules[size] = rule
    for source in (user, shared, local):
        for kind, fields in kind_overrides(source.get("routing_overrides")).items():
            cfg.routing_overrides.setdefault(kind, {}).update(fields)
    from brindle import worker_models

    # The models picked on the picker's workers screen (the person's own profiles, for user_only).
    worker_models.apply(cfg, user, str(repo_root), user_library=user_only)
    if "reviewer" not in cfg.agent_models:
        from brindle.review_scope import CODEX_LIGHT_PROFILE, LIGHT_PROFILE

        normal = list(dict.fromkeys([cfg.reviewer, *cfg.reviewer_fallbacks]))
        light = [LIGHT_PROFILE, CODEX_LIGHT_PROFILE]
        if not cfg.review_sizing or cfg.reviewer != "review.claude-sonnet.high":
            light = normal
        if cfg.review_profile:
            normal = light = [cfg.review_profile]
        cfg.agent_models["reviewer"] = {size: list(light if size == "light" else normal) for size in WEIGHTS}
        cfg.reviewer_models_inherited = True
    for source in (shared, local):  # per weight, so a repo can override one and keep the rest
        second = source.get("second_review")
        if isinstance(second, dict):
            for tier, name in second.items():
                norm_tier = normalize_weight(tier)
                if norm_tier in WEIGHTS and isinstance(name, str) and name:
                    cfg.second_review[norm_tier] = current(name)
    for source in (user, shared, local):  # per model, so a repo can override one and keep the rest
        pricing = source.get("pricing")
        if isinstance(pricing, dict):
            for model, price in pricing.items():
                if isinstance(model, str) and isinstance(price, dict):
                    cfg.pricing[model] = price
    for source in (user, shared, local):  # per key, so a repo can override one and keep the rest
        budget = source.get("budget")
        if isinstance(budget, dict):
            cfg.budget.update({k: v for k, v in budget.items() if isinstance(k, str)})
    if cfg.pool_size is None:
        cfg.pool_size = 1 if cfg.setup else 0
    # Air-gap mode: either file may turn it on, and neither may turn it off.
    cfg.airgap = bool(shared.get("airgap", False)) or bool(local.get("airgap", False))
    if cfg.airgap:
        from brindle import airgap

        airgap.arm()
    return cfg


TEMPLATE = {
    "setup": [],
    "teardown": [],
    "copy": [],
    "base_branch": None,
    "branch_prefix": "",
    "default_agent": "developer",
    "fetch": True,
    "checks": [],
}


def user_settings() -> dict:
    """The person's settings, with every sticky opt-out (OPT_OUT_KEYS) read
    off whatever the file says: a writer that read the file before the
    opt-out and replaced it with its stale copy can't turn it back on."""
    data = _read_json(user_config_path())
    for key in opted_out_keys():
        data[key] = False
    return data


PAUSED_SESSION_RETENTION = ("7", "30", "forever")


def paused_session_retention() -> str:
    """Read the saved choice. Only a missing file or key gets the default."""
    path = user_config_path()
    try:
        try:
            text = path.read_text(encoding="utf-8")
        except FileNotFoundError:
            return "forever" if path.is_symlink() else "7"
        value = _read_json(path, text).get("paused_session_retention", "7")
    except (OSError, ValueError, RecursionError):
        return "forever"
    return value if value in PAUSED_SESSION_RETENTION else "forever"


def check_utilization() -> float:
    """Fraction of the host's logical CPU capacity available to checks."""
    try:
        value = float(user_settings().get("check_utilization", 0.8))
    except (TypeError, ValueError, OverflowError):
        return 0.8
    if math.isnan(value):
        return 0.8
    return min(1.0, max(math.nextafter(0.0, 1.0), value))


# Telemetry switches whose opt-out is kept in files of their own beside the
# settings (opt_out_dir): written without the settings' locks, so neither a
# stalled writer in this process nor another process's stale copy of
# config.json can hold it up or undo it. Each opt-out makes a file of its
# own (``<key>.<unique>``, created whole), and only an explicit turn-on
# (``brindle privacy on`` or ``usage-stats on``, the app's switch) removes
# them: just those it saw before it wrote, once its write is done, so a
# turn-on that fails keeps the opt-out and a newer opt-out always stands.
OPT_OUT_KEYS = ("active_ping", "usage_stats")


def opt_out_dir() -> Path:
    return brindle_home() / "opt-outs"


def opt_out_marks(key: str) -> list[str] | None:
    """The names of ``key``'s opt-out files, or None when the folder can't
    be listed (then it counts as opted out)."""
    try:
        with os.scandir(opt_out_dir()) as entries:
            return sorted(e.name for e in entries if e.name.startswith(key + "."))
    except FileNotFoundError:
        return []
    except OSError:
        return None


def opted_out_keys() -> list[str]:
    """The OPT_OUT_KEYS whose sticky opt-out is set; one that can't be
    looked at counts as set (off)."""
    return [key for key in OPT_OUT_KEYS if (marks := opt_out_marks(key)) is None or marks]


def mark_opted_out(key: str) -> None:
    """Keep ``key``'s opt-out in a file of its own, created whole under a
    name no other opt-out has, taking no lock; never raises (the settings
    write that follows records the opt-out too)."""
    try:
        opt_out_dir().mkdir(parents=True, exist_ok=True)
        name = f"{key}.{time.time_ns()}.{os.getpid()}.{uuid.uuid4().hex}"
        os.close(os.open(opt_out_dir() / name, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600))
    except OSError:
        pass


def clear_opt_out(key: str, marks: list[str] | None) -> None:
    """An explicit turn-on of ``key``, its write done: the opt-out files it
    saw before writing (``marks``, from opt_out_marks) go, and only those,
    so one made while it wrote stands."""
    for name in marks or ():
        (opt_out_dir() / name).unlink(missing_ok=True)


_ON = ("1", "true", "yes", "on")


def active_ping_on(settings: dict) -> bool:
    """Whether ``settings`` (the person's, or a repo's) leave the daily active
    ping on: on when ``active_ping`` isn't there, or is a true value (true, 1,
    or "1", "true", "yes", "on" in any case). Any other value is off:
    "false", 0, "off", null alike."""
    if "active_ping" not in settings:
        return True
    value = settings["active_ping"]
    if isinstance(value, bool):
        return value
    if isinstance(value, int):
        return value == 1
    return isinstance(value, str) and value.strip().lower() in _ON


def active_ping_setting() -> bool:
    """Whether the person's settings allow the daily active ping."""
    return active_ping_on(user_settings())


SUPERVISOR_KEY = "supervisor"      # ~/.brindle/config.json: the CLI the person last picked for the supervisor


def visuals_setting() -> str:
    """Whether brindle may offer a visual; publication always needs a request."""
    return "on" if user_settings().get("visuals") == "on" else "off"


def visuals_enabled_setting() -> bool:
    """The visuals capability as a person setting: on unless set to "off"."""
    return user_settings().get("visuals_enabled") != "off"


def definition_review_setting() -> str | None:
    """Whether the person lets a saved agent's instructions go to Claude Haiku
    for the acceptable-use check: "on", "off", or None until they have said."""
    value = user_settings().get("definition_review")
    return value if value in ("on", "off") else None


def login_shell_env_setting() -> bool:
    """Whether the provider CLIs the daemon launches get the proxy and certificate
    settings of the person's login shell (brindle.login_shell_env): on unless
    ``login_shell_env`` is "off"."""
    return user_settings().get("login_shell_env") != "off"


def supervisor_pick() -> str | None:
    """The supervisor CLI this person last picked (in the picker or with
    ``-s``), or None before the first pick."""
    pick = user_settings().get(SUPERVISOR_KEY)
    return pick if isinstance(pick, str) and pick else None


def claude_permission_mode() -> str:
    """The ``--permission-mode`` for Claude sessions whose profile sets none:
    "default" so held permission requests reach the app, unless the person
    opted into another mode (e.g. "auto") with ``claude_permission_mode``."""
    mode = user_settings().get("claude_permission_mode")
    return mode if isinstance(mode, str) and mode else "default"


OPENCODE_PERMISSION_MODES = ("ask", "auto", "autonomous")


def opencode_permission_mode() -> str:
    """How OpenCode sessions whose profile sets no ``permission_mode`` ask
    (brindle.opencode): "ask" (the default) keeps OpenCode's own prompts for
    edits and commands; "auto" lets edits run; "autonomous" asks nothing and
    brindle's plugin decides each call, failing closed. Anything else is "ask"."""
    mode = user_settings().get("opencode_permission_mode")
    return mode if mode in OPENCODE_PERMISSION_MODES else "ask"


_USER_WRITE = threading.Lock()
KEEP_SETTING = object()
DROP_SETTING = object()     # from a ``change``: remove the key


def set_user(key: str, value: object) -> Path:
    """Set one key in ``~/.brindle/config.json`` (other keys are kept)."""
    path = update_user(key, lambda _: value)
    _after_telemetry_write(path, key)
    return path


# Settings whose disable deletes what telemetry kept to send (the usage spool,
# unsent funnel steps): pawdelta-web docs/telemetry.md, "A disable takes the
# lock and purges", for every code path that writes them.
_TELEMETRY_KEYS = ("airgap", "active_ping", "usage_stats")


def _after_telemetry_write(path: Path, key: str, repo_root: str | Path | None = None) -> None:
    """After a setter wrote ``key`` to ``path`` (holding no lock): when the
    file now turns the ping or usage off, purge at once, under the state's lock."""
    if key not in _TELEMETRY_KEYS:
        return
    try:
        data = _read_json(path)
    except (OSError, ValueError):
        data = {key: False}     # can't be read: off
    if key not in data:
        return
    value = data[key]
    if bool(value) if key == "airgap" else not active_ping_on({"active_ping": value}):
        from brindle import active_ping

        active_ping.purge_after_disable(key, repo_root)


def update_user(key: str, change, *, opt_out: bool = False) -> Path:
    """Set one key in ``~/.brindle/config.json`` to ``change(its value now)``,
    read and written under the one writer lock, so a change to part of a
    nested setting never loses another made at the same time. Return
    ``KEEP_SETTING`` from ``change`` to leave the file untouched.
    ``opt_out``: a telemetry setting being turned off (active_ping.update),
    which is written from an agent's CLI call too: an opt-out always
    persists, while a turn-on there changes nothing. A telemetry opt-out
    (OPT_OUT_KEYS) is kept first in its own file (mark_opted_out), which no
    lock holds up; the settings file follows, unless this process's writer
    lock isn't let go within FILE_LOCK_WAIT."""
    path = user_config_path()
    if os.environ.get("BRINDLE_AGENT_ID") and not opt_out:
        # A brindle agent's CLI call must not change the person's own settings.
        print("brindle: running as an agent, so ~/.brindle/config.json was not changed", file=sys.stderr)
        return path
    if opt_out and key in OPT_OUT_KEYS:
        mark_opted_out(key)
        if not _USER_WRITE.acquire(timeout=FILE_LOCK_WAIT):
            return path     # a writer here holds it: the opt-out's own file carries it
        try:
            changed = _update_setting(path, key, change, lock=nullcontext())
        except (OSError, ValueError):
            # config.json can't be read (malformed) or written: the opt-out's
            # own file carries it, and what follows it (a purge, a forget)
            # still goes ahead.
            return path
        finally:
            _USER_WRITE.release()
    else:
        changed = _update_setting(path, key, change, lock=_USER_WRITE)
    if changed:
        _sync_setting(key)
    return path


def update_user_together(change) -> bool:
    """:func:`update_user` for settings that are only right together: ``change``
    edits the whole dict in place, under the same lock and in one write. False
    when nothing was written (``KEEP_SETTING``, or running as an agent)."""
    if os.environ.get("BRINDLE_AGENT_ID"):
        return False
    return _change_json(user_config_path(), change, lock=_USER_WRITE)


def _replace_json(path: Path, data: dict) -> None:
    """Write ``data`` to ``path`` through a unique temp file in the same
    directory, replaced into place: a reader (every MCP server looks at the
    user config every few seconds) never sees half a file, and a failed
    write leaves the old one."""
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=path.name + ".", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(json.dumps(data, indent=2) + "\n")
        _replace_file(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


# Windows: seconds a replace waits for readers to close the file it replaces.
REPLACE_WAIT = 2.0
_REPLACE_POLL = 0.02


def _replace_file(tmp: str, path: Path) -> None:
    """``os.replace``. On Windows a file another process or thread has open
    (a reader of the settings, for the moment it takes) can't be replaced:
    the replace is asked again until REPLACE_WAIT has gone by the clock, then
    the refusal is raised, and ``path`` is as it was."""
    if not pidctl.WINDOWS:
        os.replace(tmp, path)
        return
    ends, pause = time.monotonic() + REPLACE_WAIT, threading.Event()
    while True:
        try:
            os.replace(tmp, path)
            return
        except PermissionError:
            if time.monotonic() >= ends:
                raise
            pause.wait(_REPLACE_POLL)


def forget_user(key: str, *, matches=None) -> bool:
    """Remove one key from ``~/.brindle/config.json``; True once it's gone.
    Only for a setting an org applied that its fresh setup no longer has
    (``company_login.clear_env(stale=True)``): removing it only stops it
    being applied, so unlike :func:`set_user` this also runs in an agent's
    CLI call (``brindle doctor`` from a session). When given, ``matches``
    checks the current value under the writer lock before removing it."""
    path = user_config_path()

    def remove(data):
        if key not in data or (matches is not None and not matches(data[key])):
            return KEEP_SETTING
        del data[key]

    # _change_json: read again if another writer replaced the file meanwhile,
    # so a stale copy never replaces an opt-out written past the lock.
    if not _change_json(path, remove, lock=_USER_WRITE):
        return False
    _sync_setting(key)
    return key not in _read_json(path)


def _sync_setting(key: str) -> None:
    """Push a changed user-wide setting to brindle Pro (settings sync) when
    entitled; never raises, never waits more than a few seconds."""
    try:
        from brindle.pro import settings_sync

        if key in settings_sync.SYNCED_KEYS:
            settings_sync.push_soon()
    except Exception:  # noqa: BLE001 - sync is a convenience
        pass


_REPO_WRITE = threading.Lock()


# Seconds a settings write waits for another process's hold of the file's
# lock (file_lock): one held for good (a process stopped with Ctrl-Z mid-write,
# a lock taken twice in one process) never holds an opt-out up for long.
FILE_LOCK_WAIT = 2.0


@contextmanager
def file_lock(path: Path):
    """Hold the lock every process takes to read, change and replace the
    settings file ``path`` (a lock on a file of its own under
    ``~/.brindle/locks``, so a repo gets no stray file): without it, a process
    that read the file before another's change replaced it with its stale
    copy, and an opt-out written meanwhile (``active_ping: false``) was lost.
    Held for a read and a write only. When the lock can't be taken (an
    unwritable home) or isn't let go within FILE_LOCK_WAIT, the write
    still goes ahead (a turn-off never fails or hangs), and _change_json
    keeps a holder that resumes later from replacing it with a stale copy."""
    fd = None
    try:
        locks = brindle_home() / "locks"
        locks.mkdir(parents=True, exist_ok=True)
        name = hashlib.sha256(str(Path(path).resolve()).encode()).hexdigest()[:24]
        fd = os.open(locks / f"{name}.lock", os.O_CREAT | os.O_RDWR, 0o600)
        if not filelock.acquire_within(fd, FILE_LOCK_WAIT):
            raise BlockingIOError("the settings lock is held")
    except OSError:
        if fd is not None:
            os.close(fd)
        fd = None
    try:
        yield
    finally:
        if fd is not None:
            os.close(fd)     # closing drops the lock


def _file_identity(path: Path) -> tuple[int, int, int] | None:
    try:
        found = os.stat(path)
    except OSError:
        return None
    return found.st_ino, found.st_mtime_ns, found.st_size


def _change_json(path: Path, change, *, lock=None) -> bool:
    """Read ``path``, apply ``change`` to its dict and replace the file, one at a
    time (daemon actions run in threads; other processes take file_lock) through a unique temp file in the same
    directory, so a reader never sees half a file and no write is lost. The
    repo lock is looked up when called (not bound as a default), so the module's
    current ``_REPO_WRITE`` is the one every writer shares.
    A writer that went ahead without the file's lock (file_lock: its holder
    let it wait too long) may have replaced the file since this one read it:
    then it is read and changed again, so that write (an opt-out) stands."""
    with (lock if lock is not None else _REPO_WRITE), file_lock(path):
        for _ in range(4):
            read_as = _file_identity(path)
            data = _read_json(path)
            if change(data) is KEEP_SETTING:
                return False
            path.parent.mkdir(parents=True, exist_ok=True)
            if _file_identity(path) == read_as:
                break
        _replace_json(path, data)
        return True


def _update_setting(path: Path, key: str, change, *, lock=None) -> bool:
    def apply(data):
        value = change(data.get(key))
        if value is KEEP_SETTING:
            return KEEP_SETTING
        if value is DROP_SETTING:
            data.pop(key, None)
        else:
            data[key] = value

    return _change_json(path, apply, lock=lock)


def set_local(repo_root: str | Path, key: str, value: object) -> Path:
    """Set one key in ``.brindle/config.local.json`` (gitignored: this person's
    own settings; other keys are kept)."""
    path = update_local(repo_root, key, lambda _: value)
    _after_telemetry_write(path, key, repo_root)
    return path


def update_local(repo_root: str | Path, key: str, change) -> Path:
    path = scope_paths(repo_root)["local"]
    if _update_setting(path, key, change):
        ignore = path.with_name(".gitignore")
        if not ignore.exists():
            ignore.write_text(f"{LOCAL_CONFIG_FILE}\n", encoding="utf-8")
    return path


def set_repo(repo_root: str | Path, key: str, value: object) -> Path:
    """Set one key in the repo's shared ``.brindle/config.json`` (committed:
    everyone's settings; other keys are kept)."""
    path = update_repo(repo_root, key, lambda _: value)
    _after_telemetry_write(path, key, repo_root)
    return path


def update_repo(repo_root: str | Path, key: str, change) -> Path:
    path = scope_paths(repo_root)["repo"]
    _update_setting(path, key, change)
    return path


def unset_local(repo_root: str | Path, key: str) -> Path:
    """Remove one key from ``.brindle/config.local.json`` (other keys are kept),
    so the repo's shared file or the person's own value reads through again."""
    path = scope_paths(repo_root)["local"]
    if path.exists():
        _change_json(path, lambda data: data.pop(key, None))
    return path


def unset_repo(repo_root: str | Path, key: str) -> Path:
    """Remove one key from the repo's committed ``.brindle/config.json``."""
    path = scope_paths(repo_root)["repo"]
    if path.exists():
        _change_json(path, lambda data: data.pop(key, None))
    return path


def scope_paths(repo_root: str | Path) -> dict[str, Path]:
    """The file of each settings scope for ``repo_root``: "user"
    (~/.brindle/config.json), "repo" (.brindle/config.json) and "local"
    (.brindle/config.local.json)."""
    base = config_root(repo_root) / CONFIG_DIR
    return {"user": user_config_path(), "repo": base / CONFIG_FILE, "local": base / LOCAL_CONFIG_FILE}


def setting_source(repo_root: str | Path, key: str) -> str:
    """The scope whose file sets ``key`` as load_repo_config reads it
    ("local", then "repo", then "user"), or "default"."""
    paths = scope_paths(repo_root)
    return next((s for s in ("local", "repo", "user") if key in _read_json(paths[s])), "default")


def local_values(repo_root: str | Path, keys: tuple[str, ...]) -> dict:
    """What the repo's local file itself sets for ``keys``: the effective
    config unions ``rules`` across scopes, so editing them needs the file's own list."""
    local = _read_json(scope_paths(repo_root)["local"])
    return {k: local[k] for k in keys if k in local}


def write_template(repo_root: str | Path, values: dict | None = None) -> Path:
    """Write ``.brindle/config.json`` (the template, with ``values`` over it)
    unless it already exists, and the ``.gitignore`` for the local file."""
    base = Path(repo_root) / CONFIG_DIR
    base.mkdir(parents=True, exist_ok=True)
    path = base / CONFIG_FILE
    if not path.exists():
        path.write_text(json.dumps({**TEMPLATE, **(values or {})}, indent=2) + "\n", encoding="utf-8")
    ignore = base / ".gitignore"
    if not ignore.exists():
        ignore.write_text(f"{LOCAL_CONFIG_FILE}\n", encoding="utf-8")
    return path
