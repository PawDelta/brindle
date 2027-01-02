"""Permission policy: brindle decides a worker's tool-permission requests from
the structured request the agent CLI hands its hook (tool name and input),
never from the terminal.

Provider-neutral core. A provider's hook turns its own payload into a
``Request`` (``from_claude`` for Claude Code's ``PermissionRequest`` hook,
``from_codex`` for Codex's, ``from_agy`` for Antigravity's ``PreToolUse``) and
calls ``decide``, which
returns ``allow``, ``deny`` or ``ask`` with a reason. ``ask`` means "no
decision": the CLI shows its normal prompt to the person.

Rules are data::

    {"id": "3f2a91c0", "kind": "bash", "match": "npm test", "match_type": "exact",
     "decision": "allow", "source": "user", "created": 1767225600.0}

``kind`` is read | write | edit | bash | fetch | mcp | other. ``match_type`` is
``exact``, ``prefix`` or ``glob`` (``fnmatch``: ``*`` also crosses ``/``; no
regular expressions). What a rule is matched against depends on the kind: a
bash rule against the whole command; a path rule against the resolved
absolute path, the path as given, and the path relative to the worktree and
the repo root (``~`` in a rule means the home directory); a fetch rule
against the URL; mcp/other against the tool name. A few named matchers
(``tracked``, ``check``, ``git-readonly``, ``git-push``, ``git-force``,
``push``, ``worktree``, ``readonly-pipeline``) are code, not patterns: a
``push`` rule's match is ``"<source> → <destination>"`` (globs on both sides;
``@default`` is the repo's default branch), matched against every ``git push``
in the command.

Shell commands that print credentials are always denied. Otherwise every
rule in force lives in the person's store, where it can be edited or
removed, the ones a preset seeded included (see
``PRESETS``: Autonomous, the default for a new store, Permissive, Standard
and Secure; ``apply_preset`` seeds the store and records the choice). A
rule's ``decision`` is allow, deny or ask: an ask rule names what a person
must decide, with ``limits`` on how far a saved approval may reach (its
``max_scope`` level or pattern, and ``life``: session, time with ``minutes``,
or forever). What no rule covers follows the store's ``unmatched`` setting
(ask, allow or deny). A rule may carry ``expires`` (a timed rule) and
``exclusions`` (requests it doesn't apply to: a deny's exceptions).

Saved actions (``SavedAction``, from the app's Inbox) are the person's own
allow and deny decisions, with a structured scope, the exact request they
came from and an expiry for timed ones. A saved deny stops a matching ask;
a saved allow resolves one only within the ask rule's limits, never past a
deny rule, and never once expired (see brindle.permission_grants).

Precedence: any matching deny wins; else any matching ask (then a saved
action may settle it); else any matching allow; else the unmatched setting.
Specificity never matters. An allow rule for bash only ever applies to a
single simple command (letters, digits, spaces and ``_-./:=@%+,`` only): a
command with any other character (``;``, ``|``, ``&``, ``$``, quotes, globs,
redirections, newlines...) is never auto-allowed as a whole. A list of
commands joined only by ``&&``, ``;`` or ``|`` is allowed when an allow rule
covers every part (word by word, as the shell will run it, with quoted or
escaped characters treated literally) and nothing else can run or write
(see compound_parts); a deny on any part denies it. Anything unknown or
unparseable is checked against shell/unchecked below. Longer commands
(substitutions, assignments, loops, conditionals, [[ ]], heredocs as data)
are read as the simple commands they run
(read_parts), each decided as if run alone: it gets no more power than its
parts run one by one, and a part that's denied or asks does so at any depth.
What the reader can't tell (a program only the run knows, an eval, a program
fed what it will run, syntax it doesn't read) gets shell/unchecked's answer
(brindle.permission_groups.unverifiable); an unresolved syntax ask returns
to the agent as a deny with rewrite guidance, unless only opaque code input
remains for the person to decide on.

Where rules come from (``source``): ``preset`` (seeded by the chosen preset),
``repo`` (``<repo>/.brindle/permissions.json``: only its deny rules are used,
so a repo can narrow but never broaden), ``user`` (``brindle permissions
allow|deny`` or the app) and ``learned`` (a suggestion the person accepted).
Preset, user and learned rules live in ``~/.brindle/permissions.json`` with
the saved actions, the approval counts learning keeps and the asks of the
last day (per-rule prompt counts).

Learning: when a request fell to ask and the person approved it in the CLI
(for Claude Code: the tool's PostToolUse arrives for the same tool_use_id),
brindle counts that approval for the request's exact pattern. Nothing becomes a
rule on its own: a pattern approved at least SUGGEST_AFTER times is shown by
``brindle permissions suggestions`` and becomes a rule only on ``accept``.
"""

from __future__ import annotations

import fnmatch
import functools
import glob
import hashlib
import itertools
import json
import math
import os
import posixpath
import re
import secrets
import shlex
import subprocess
import time
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import asdict, dataclass, field, replace
from pathlib import Path
from typing import Callable, Iterator

from brindle import pidctl, private_file, spawn
from brindle import paths as pathkeys
from brindle.config import CONFIG_DIR, config_root, brindle_home

KINDS = ("read", "write", "edit", "bash", "fetch", "mcp", "other")
# A supervisor's attachment in Team chat (spec.md 5.16): a request of kind "other" whose tool is
# "chat/attach-file:<conv>:<name>", and the org grouping that covers every one of them.
ATTACH_FILE = "chat/attach-file"
CHAT_READ = "chat/read"       # a Team chat read beyond its work request, by a session started for one
PATH_KINDS = ("read", "write", "edit")
DECISIONS = ("allow", "deny", "ask")
MATCH_TYPES = ("exact", "prefix", "glob")
BUILTIN_MATCHERS = ("tracked", "check", "git-readonly", "git-push", "git-force", "push", "worktree",
                    "readonly-pipeline", "rm-destructive", "outside-own-worktree")
SOURCES = ("preset", "repo", "user", "learned", "profile", "org")
STORE_SOURCES = ("preset", "user", "learned")    # what the person's store holds
# Every field a stored rule may have (Rule.to_dict, and the 0.4.7 editor's rows).
RULE_FIELDS = frozenset({"id", "kind", "match", "match_type", "decision", "source", "created", "limits", "expires",
                         "exclusions", "label", "repo_root", "expires_at", "editable", "protected", "person_only"})
UNMATCHED = ("ask", "allow", "deny")             # Store.unmatched: what no rule covers
# How far a saved approval of a push may reach (an ask rule's limits.max_scope), narrowest first.
LEVELS = ("branch", "destination", "remote", "repository", "all")
LIVES = ("session", "time", "forever")           # how long a rule's approvals, or a saved action, last
PUSH_ARROW = " → "                                # a push rule's "<source> → <destination>"
DEFAULT_BRANCH = "@default"                       # in a push pattern: the repo's default branch
SUGGEST_AFTER = 2
PROMPT_WINDOW = 86400.0                           # seconds of asks kept for per-rule prompt counts
FILE = "permissions.json"
# 1: before presets (built-in rules outside the store); 2: the 0.4.7 engine's
# (built-ins, editor rules, remembered grants); 3: presets and saved actions.
# A newer store is read fail-closed and never rewritten (Store.unsupported_version).
STORE_VERSION = 3

# A command an allow rule may cover: one simple command, nothing the shell
# would treat specially.
SIMPLE_COMMAND = re.compile(r"[A-Za-z0-9_\-./:=@%+, ]+")
_NO_TILDE = re.compile(r"[^~]")
# SIMPLE_COMMAND plus unquoted pathname patterns, only to decide whether a
# restriction could apply. Never used to grant allows.
RESTRICTION_WORD = re.compile(r"[A-Za-z0-9_\-./:=@%+, *?\[\]]+")
# A heredoc's body, from its delimiter line to the closing line.
_HEREDOC = re.compile(r"<<-?[ \t]*([\"']?)(\w+)\1[^\n]*\n.*?\n[ \t]*\2[ \t]*(?=\n|$)", re.DOTALL)
# The operators a compound command may join its parts with ("" ends it).
COMPOUND_SEPARATORS = ("&&", ";", "|", "")
READONLY_GIT = ("status", "diff", "log", "show", "rev-list")
# Options that make an otherwise read-only git command write or read files
# outside the repo.
GIT_UNSAFE_OPTIONS = ("--output", "--ext-diff", "--no-index", "-O")
FORCE_OPTIONS = ("--force", "--force-with-lease", "--force-if-includes")


@dataclass(frozen=True)
class Request:
    """One tool-permission request, as any provider's hook describes it."""
    provider: str
    kind: str
    tool: str
    cwd: str = ""
    worktree: str = ""
    repo_root: str = ""
    command: str | None = None
    path: str | None = None
    url: str | None = None
    agent: str = ""        # the asking agent's id (session_roots), when the hook knows it
    supervisor: bool = False   # asked by a supervisor (an interactive session): see control_socket

    def target(self) -> str:
        return self.command or self.path or self.url or self.tool

    def summary(self, width: int = 200) -> str:
        text = f"{self.tool}: {self.target()}" if self.target() != self.tool else self.tool
        text = " ".join(text.split())
        return text if len(text) <= width else text[: width - 1] + "…"

    def to_dict(self) -> dict:
        data = asdict(self)
        if not self.supervisor:
            del data["supervisor"]   # recorded requests (and their digests) as before the field
        return data

    @classmethod
    def from_dict(cls, data: dict) -> "Request":
        names = {f for f in cls.__dataclass_fields__}
        return cls(**{k: v for k, v in data.items() if k in names})


def _number(value: object) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value)


def clean_limits(limits: object) -> dict | None:
    """An ask rule's limits, validated: ``max_scope`` (a LEVELS entry for
    pushes, else a pattern a saved action must stay inside), ``life`` (a
    LIVES entry, or "once": no saved approval settles it) and, for life
    "time", ``minutes``. None when nothing valid is given."""
    if not isinstance(limits, dict):
        return None
    out: dict = {}
    scope = limits.get("max_scope")
    if isinstance(scope, str) and scope:
        out["max_scope"] = scope
    life = limits.get("life")
    if life in (*LIVES, "once"):
        out["life"] = life
        minutes = _number(limits.get("minutes"))
        if life == "time":
            if minutes is None or minutes <= 0:
                return None
            out["minutes"] = minutes
    return out or None


@dataclass(frozen=True)
class Rule:
    kind: str
    match: str
    match_type: str
    decision: str
    source: str = "user"
    created: float = 0.0
    id: str = ""
    limits: dict | None = field(default=None, hash=False)   # an ask rule's: how far a saved approval may reach
    expires: float | None = None        # a timed rule: epoch seconds after which it no longer applies
    exclusions: tuple = ()              # Rules: a request any of them matches is not this rule's
    label: str = ""                     # a person's name for it (the app's)
    repo_root: str | None = None        # the one repo (resolved) it applies in; None: every repo
    # An ask only the person answers: never routed to the worker's supervisor first
    # (brindle.permission_routing).
    person_only: bool = False

    def __post_init__(self) -> None:
        if not self.id:
            object.__setattr__(self, "id", rule_id(self.kind, self.match_type, self.match, self.decision))
        if not isinstance(self.exclusions, tuple):
            object.__setattr__(self, "exclusions", tuple(self.exclusions))

    def describe(self) -> str:
        if self.match_type in BUILTIN_MATCHERS and not (self.match_type == "push" and PUSH_ARROW in self.match):
            return self.match
        return f"{self.kind} {self.match_type} {self.match!r}"

    def expired(self, now: float | None = None) -> bool:
        return self.expires is not None and self.expires <= (time.time() if now is None else now)

    def to_dict(self) -> dict:
        out = {"id": self.id, "kind": self.kind, "match": self.match, "match_type": self.match_type,
               "decision": self.decision, "source": self.source, "created": self.created}
        if self.limits:
            out["limits"] = dict(self.limits)
        if self.expires is not None:
            out["expires"] = self.expires
        if self.exclusions:
            out["exclusions"] = [x.to_dict() for x in self.exclusions]
        if self.label:
            out["label"] = self.label
        if self.repo_root:
            out["repo_root"] = self.repo_root
        if self.person_only:
            out["person_only"] = True
        return out

    @classmethod
    def from_dict(cls, data: dict, source: str | None = None, *, depth: int = 0) -> "Rule | None":
        """A rule read from a file, or None if it isn't a valid one. A field
        this engine doesn't know may narrow the rule in a way it can't
        evaluate, so such a row is not a rule here (load_store keeps it, see
        Store.blocking_rules). ``expires_at`` is the 0.4.7 engine's name for
        ``expires``."""
        if not isinstance(data, dict) or data.keys() - RULE_FIELDS or depth > 8:
            return None
        try:
            kind, match = str(data["kind"]), str(data["match"])
            match_type = str(data.get("match_type", "exact"))
            decision = str(data["decision"])
        except (KeyError, TypeError):
            return None
        if (kind not in KINDS or match_type not in (*MATCH_TYPES, *BUILTIN_MATCHERS)
                or decision not in DECISIONS or not match):
            return None
        src = source or str(data.get("source", "user"))
        if src not in (*STORE_SOURCES, "repo"):
            src = "user"
        try:
            created = float(data.get("created") or 0)
        except (TypeError, ValueError):
            created = 0.0
        raw = data.get("expires", data.get("expires_at"))
        expires = _number(raw)
        if raw is not None and (expires is None or not math.isfinite(expires) or expires <= 0):
            return None
        repo = data.get("repo_root")
        if repo is not None and (not isinstance(repo, str) or not os.path.isabs(repo)):
            return None
        rows = data.get("exclusions") or []
        if not isinstance(rows, list) or len(rows) > 100:
            return None
        exclusions = tuple(cls.from_dict(d, src, depth=depth + 1) for d in rows)
        if any(x is None or x.kind != kind for x in exclusions):
            return None    # an exception it can't read: the rule might apply to less than it says
        id_ = data.get("id") if isinstance(data.get("id"), str) else ""
        label = data.get("label") if isinstance(data.get("label"), str) else ""
        return cls(kind, match, match_type, decision, src, created, id_,
                   clean_limits(data.get("limits")) if decision == "ask" else None, expires, exclusions, label,
                   os.path.realpath(repo) if repo else None, data.get("person_only") is True)


@dataclass
class SavedAction:
    """A decision the person saved from the Inbox: allow or deny requests of
    ``kind`` (a KINDS entry, or ``push``) whose key (brindle.permission_grants
    .ask_key) ``pattern`` covers. ``scope``/``level`` say which rung of the
    scope ladder the pattern is (exact, general, repository, ...); ``request``
    is the exact request it was saved from; ``life`` session (of ``session``,
    a root agent), time (``minutes``, until ``expires``) or forever; ``repo``
    the repo root it applies in, or None for every repo. One migrated from
    brindle 0.4.7 may also carry its ``binding`` (the approving ``owner``,
    the repo's ``git_dir``, a push's remote ``url``: permission_grants
    ._binding_holds) and ``uses_left`` (None: no use budget)."""
    id: str
    kind: str
    pattern: str
    decision: str                       # allow | deny
    scope: str = "exact"
    level: str | None = None
    request: dict = field(default_factory=dict)
    life: str = "forever"
    minutes: float | None = None
    expires: float | None = None
    session: str | None = None
    repo: str | None = None
    created: float = 0.0
    note: str = ""
    binding: dict = field(default_factory=dict)
    uses_left: int | None = None

    def expired(self, now: float | None = None) -> bool:
        return self.expires is not None and self.expires <= (time.time() if now is None else now)

    def to_dict(self) -> dict:
        return {k: v for k, v in asdict(self).items() if v not in (None, "", {})}

    @classmethod
    def from_dict(cls, data: dict) -> "SavedAction | None":
        try:
            id_, kind, pattern, decision = (str(data["id"]), str(data["kind"]), str(data["pattern"]),
                                            str(data["decision"]))
        except (KeyError, TypeError):
            return None
        if kind not in (*KINDS, "push") or decision not in ("allow", "deny") or not pattern or not id_:
            return None
        life = data.get("life") if data.get("life") in LIVES else "forever"
        request = data.get("request") if isinstance(data.get("request"), dict) else {}
        text = {k: (data.get(k) if isinstance(data.get(k), str) else None) for k in ("level", "session", "repo")}
        binding = data.get("binding", {})
        uses = data.get("uses_left")
        if (not isinstance(binding, dict) or not all(isinstance(v, str) for v in binding.values())
                or uses is not None and (type(uses) is not int or uses < 0)):
            return None    # a bound it can't read: never an unbounded allow
        return cls(id_, kind, pattern, decision, str(data.get("scope") or "exact"), text["level"], request, life,
                   _number(data.get("minutes")), _number(data.get("expires")), text["session"], text["repo"],
                   _number(data.get("created")) or 0.0, str(data.get("note") or ""), dict(binding), uses)


@dataclass(frozen=True)
class Decision:
    decision: str  # allow | deny | ask
    reason: str
    rule: Rule | None = None
    # An ask's: every ask rule that matches it (its parts and each push included).
    # ``rule`` is the strictest of them; a saved allow must fit all of their limits.
    asks: tuple = ()
    # The id of the saved action that settled it (permission_grants.settle), if one did.
    saved: str | None = None


def rule_id(kind: str, match_type: str, match: str, decision: str) -> str:
    return hashlib.sha1(f"{kind}\0{match_type}\0{match}\0{decision}".encode()).hexdigest()[:8]


# -- presets ----------------------------------------------------------------------------------
#
# A preset is a named starting set of ordinary rules (source "preset") and an
# ``unmatched`` setting. Choosing one replaces the preset-sourced rules in the
# store and leaves the person's own and learned rules alone. Every seeded rule
# can be edited or removed afterwards: none is built in.


def _seed(id_: str, kind: str, match: str, match_type: str, decision: str, **extra) -> Rule:
    return Rule(kind, match, match_type, decision, "preset", 0.0, id_, **extra)


def _preset(kind: str, match: str, match_type: str, decision: str) -> Rule:
    return Rule(kind, match, match_type, decision, "preset", 0.0, "")


PRESET_COMMANDS = ("aws", "uv", "pytest", "python", "npm", "pnpm", "yarn", "docker", "cargo", "go", "make", "gh",
                   "brindle baseline")
# The everyday commands the Standard, Permissive and Autonomous presets allow outright.
PRESET_RULES = tuple(
    rule
    for cmd in PRESET_COMMANDS
    for rule in (
        _preset("bash", cmd, "exact", "allow"),
        _preset("bash", f"{cmd} ", "prefix", "allow"),
    )
)

# Credential files and the daemon's token (with it an agent could act as the
# person, brindle.daemon.auth): denied by every preset, as ordinary rules.
CREDENTIAL_DENIES: tuple[Rule, ...] = (
    _seed("d-ssh", "read", "~/.ssh*", "glob", "deny"),
    _seed("d-aws", "read", "~/.aws*", "glob", "deny"),
    _seed("d-gnupg", "read", "~/.gnupg*", "glob", "deny"),
    _seed("d-daemon", "read", "*/.brindle/daemon.json*", "glob", "deny"),
    _seed("d-daemon-sh", "bash", "*daemon.json*", "glob", "deny"),
    _seed("d-env", "read", "*/.env*", "glob", "deny"),
    _seed("d-env-rel", "read", ".env*", "glob", "deny"),
)
# What every preset lets a worker do without asking: read what git tracks, run
# the repo's checks, the read-only git commands and read-only pipelines.
ROUTINE_ALLOWS: tuple[Rule, ...] = (
    _seed("d-tracked", "read", "a file git tracks in the worktree or repo root", "tracked", "allow"),
    _seed("d-checks", "bash", "exactly one of the repo's `checks` commands", "check", "allow"),
    _seed("d-git-ro", "bash", "git status / diff / log / show", "git-readonly", "allow"),
    _seed("d-readonly", "bash", "a pipeline of read-only commands (grep, ls, cat, head, sed -n ...)",
          "readonly-pipeline", "allow"),
)
DESTRUCTIVE_DENIES: tuple[Rule, ...] = (
    _seed("d-git-force", "bash", "a git command that discards work (a force flag other than add -f or "
          "worktree add -f, push --delete, branch -D, reset --hard, switch --discard-changes)", "git-force", "deny"),
    _seed("d-rm", "bash", "a recursive rm of the root, a top-level folder or the home directory",
          "rm-destructive", "deny"),
)
# A push into a release branch starts a signed build (app-release.yml): every
# preset asks the person for it each time (never a supervisor), and no saved
# approval settles it (life "once").
RELEASE_ASKS: tuple[Rule, ...] = (
    _seed("d-push-release", "bash", f"*{PUSH_ARROW}release", "push", "ask", limits={"life": "once"},
          person_only=True),
    _seed("d-push-release-sub", "bash", f"*{PUSH_ARROW}release/*", "push", "ask", limits={"life": "once"},
          person_only=True),
)
# The rules of before presets, kept for stores written then (load_store migrates them).
LEGACY_DEFAULT_IDS = ("d-tracked", "d-checks", "d-git-ro", "d-git-push", "d-git-force", "d-ssh", "d-aws",
                      "d-gnupg", "d-daemon", "d-daemon-sh", "d-env", "d-env-rel")


def _push_default(max_scope: str, life: str, minutes: float | None = None) -> Rule:
    """Pushes into the repo's default branch ask the person, with limits on saved approvals."""
    limits = {"max_scope": max_scope, "life": life}
    if minutes is not None:
        limits["minutes"] = minutes
    return _seed("d-push-default", "bash", f"*{PUSH_ARROW}{DEFAULT_BRANCH}", "push", "ask", limits=limits,
                 person_only=True)


def _autonomous() -> list[Rule]:
    return [*ROUTINE_ALLOWS, *PRESET_RULES, *CREDENTIAL_DENIES, *DESTRUCTIVE_DENIES,
            _push_default("all", "forever"), *RELEASE_ASKS]


def _permissive() -> list[Rule]:
    return [*ROUTINE_ALLOWS, *PRESET_RULES,
            _seed("d-read-worktree", "read", "a file in the worktree", "worktree", "allow"),
            _seed("d-write-worktree", "write", "a file in the worktree", "worktree", "allow"),
            _seed("d-edit-worktree", "edit", "a file in the worktree", "worktree", "allow"),
            *CREDENTIAL_DENIES, *DESTRUCTIVE_DENIES, _push_default("remote", "forever"), *RELEASE_ASKS]


def _standard() -> list[Rule]:
    return [*ROUTINE_ALLOWS, *PRESET_RULES, *CREDENTIAL_DENIES, *DESTRUCTIVE_DENIES,
            _push_default("destination", "time", 30), *RELEASE_ASKS]


def _secure() -> list[Rule]:
    short = {"max_scope": "*", "life": "time", "minutes": 15}
    return [*ROUTINE_ALLOWS[:3], *CREDENTIAL_DENIES, *DESTRUCTIVE_DENIES,
            _push_default("branch", "time", 15), *RELEASE_ASKS,
            _seed("d-write-ask", "write", "*", "glob", "ask", limits=short),
            _seed("d-edit-ask", "edit", "*", "glob", "ask", limits=short),
            _seed("d-bash-ask", "bash", "*", "glob", "ask", limits=short),
            _seed("d-fetch-ask", "fetch", "*", "glob", "ask", limits=short)]


# name -> (rules, unmatched, one-line description). Rules are built on each
# call so PRESET_RULES can be adjusted (tests) before a store is seeded.
PRESETS: dict[str, tuple] = {
    "autonomous": (_autonomous, "allow",
                   "Agents work without stopping. Everything runs automatically except pushes into the "
                   "default branch and destructive actions."),
    "permissive": (_permissive, "ask",
                   "Fewer interruptions for trusted teams. Edits in the worktree and everyday commands run; "
                   "the rest asks, and approvals can be saved for good."),
    "standard": (_standard, "ask",
                 "Routine reads and everyday commands run freely. Changes and sensitive actions ask within "
                 "a defined scope."),
    "secure": (_secure, "deny",
               "Narrow scopes, 15-minute approvals and a deny for anything no rule covers."),
}
DEFAULT_PRESET = "autonomous"       # for a store that has none yet (a new person)
MIGRATED_PRESET = "standard"        # for a store from before presets: what its rules amounted to


def preset_rules(name: str) -> list[Rule]:
    """The rules preset ``name`` seeds (ValueError for an unknown name)."""
    if name not in PRESETS:
        raise ValueError(f"unknown preset {name!r}: one of {', '.join(PRESETS)}")
    return list(PRESETS[name][0]())


def autonomous(cfg) -> bool:
    """Whether the repo's policy is on and the person's store runs what no
    rule covers: the Autonomous preset. With the policy off, presets do nothing."""
    try:
        return cfg.permission_policy == "on" and load_store().unmatched == "allow"
    except Exception:  # noqa: BLE001
        return False


def preset_unmatched(name: str) -> str:
    return (PRESETS.get(name) or SESSION_PRESETS[name])[1]


# -- session presets: the restricted session (docs/design/team-chat/spec.md 5.12) ------------------
#
# A session started from an accepted work request runs under a preset of its own, never one of
# PRESETS: the Settings picker lists those, and choose_preset refuses any other name. Its one
# record is the person's store (Store.session_presets[<root id>], written by
# service.sessions.start before the session's first process starts), and decide looks it up by
# the session every caller already passes. The answer is the stricter of the preset's own
# (restricted_decision: the never list, then the preset's rules and groups, then ask; saved
# actions ignored) and the caller's own deny and ask rules. An ask under it is the person's
# alone and approvable only once (life "once"): no saved "Allow" settles it.

RESTRICTED = "restricted"
# A deploy (Decision 82): a command any of whose words is or contains one of these, each named
# program with one of its subcommands (None: every command of it). Refused whatever is
# answered; a deploy this list misses is unmatched, so it asks the owner once.
DEPLOY_WORDS = re.compile(r"deploy|publish", re.IGNORECASE)
DEPLOY_COMMANDS: dict[str, tuple[str, ...] | None] = {
    "kubectl": ("apply", "create", "delete", "patch", "replace", "rollout", "scale"),
    "helm": ("install", "upgrade", "uninstall", "rollback"),
    "terraform": ("apply", "destroy", "import"), "tofu": ("apply", "destroy", "import"),
    "pulumi": ("up", "destroy"), "cdk": ("deploy",), "docker": ("push",), "podman": ("push",),
    "twine": ("upload",), "gh": ("release",), "aws": None, "gcloud": None, "az": None,
}
# Programs that reach another host (network fetches), and git's subcommands that do.
NETWORK_PROGRAMS = ("curl", "wget", "http", "https", "xh", "nc", "ncat", "netcat", "ssh", "scp", "sftp", "ftp",
                    "telnet")
GIT_NETWORK = ("fetch", "pull", "clone", "ls-remote")
# brindle's own tools a restricted session may call: the read-only ones and the one it reports
# through (the request's status).
RESTRICTED_MCP_TOOLS = ("team_search", "team_read", "team_list", "kb_search", "decisions", "read_messages",
                        "team_request_status")
# The rule every ask under a session preset carries: the person's own, once at a time.
RESTRICTED_ASK = Rule("other", "*", "glob", "ask", "preset", 0.0, "d-restricted-ask", limits={"life": "once"},
                      person_only=True)


def restricted_rules(write_files: bool = False) -> list[Rule]:
    """The restricted preset's rules: reads of the worktree, the routine allows, local git (add
    and commit, besides the read-only commands), writes in the worktree only with
    ``write_files``, and the denies every preset has."""
    if write_files:
        writes = [_seed("d-r-write", "write", "a file in the worktree", "worktree", "allow"),
                  _seed("d-r-edit", "edit", "a file in the worktree", "worktree", "allow")]
    else:
        writes = [_seed("d-r-write", "write", "*", "glob", "deny"), _seed("d-r-edit", "edit", "*", "glob", "deny")]
    local_git = [rule for cmd in ("git add", "git commit")
                 for rule in (_preset("bash", cmd, "exact", "allow"), _preset("bash", f"{cmd} ", "prefix", "allow"))]
    # A shell command's file operands and expansions are reads too (readonly_pipeline checks each
    # against the read denies), so the worktree boundary restricted_never puts on the path tools
    # is a read deny here as well.
    # A check can execute code the session just wrote. The command being configured
    # by the owner is no longer enough to trust what it runs.
    routine = [replace(rule, decision="ask") if write_files and rule.match_type == "check" else rule
               for rule in ROUTINE_ALLOWS]
    return [*routine, _seed("d-r-read", "read", "a file in the worktree", "worktree", "allow"), *writes,
            _seed("d-r-read-outside", "read", "a file outside its own worktree", "outside-own-worktree", "deny"),
            *local_git, *CREDENTIAL_DENIES, *DESTRUCTIVE_DENIES,
            _seed("d-r-push", "bash", "git push", "git-push", "deny"),
            _seed("d-r-env-write", "write", "*/.env*", "glob", "deny"),
            _seed("d-r-env-edit", "edit", "*/.env*", "glob", "deny")]


# name -> (rules, unmatched, one-line description), as PRESETS.
SESSION_PRESETS: dict[str, tuple] = {
    RESTRICTED: (restricted_rules, "ask",
                 "Work accepted from an outside agent: its own worktree, local git and tests; never a push, "
                 "merge, deploy, install, secret or network fetch; anything else asks the owner once."),
}


PRESET_GONE = ("this session was started under a restricted preset that is no longer recorded, so it runs "
               "nothing until its owner starts it again")
# The preset one decision reads (decide's ``preset_required``): read once, so the answer for the
# whole decision can't see the entry vanish between two reads.
_pinned_preset: ContextVar[dict[str, tuple[str, bool]] | None] = ContextVar("brindle_pinned_preset", default=None)


def session_preset(session: str | None) -> tuple[str, bool] | None:
    """The preset the session (a root agent's id) runs under, and whether it may write files in
    its worktree; None for a session with none (the person's own policy)."""
    if not session:
        return None
    if session in (_pinned_preset.get() or {}):
        return _pinned_preset.get()[session]
    store = load_store()
    name = store.session_presets.get(session)
    if name is None:
        return None
    return (name if name in SESSION_PRESETS else RESTRICTED), session in store.session_writes


def set_session_preset(root_id: str, name: str, *, write_files: bool = False) -> None:
    """Record that session ``root_id`` runs under ``name`` (ValueError for one not in
    SESSION_PRESETS). Raises when the store can't be written: then nothing may launch."""
    if name not in SESSION_PRESETS:
        raise ValueError(f"unknown session preset {name!r}: one of {', '.join(SESSION_PRESETS)}")
    with editing() as store:
        store.session_presets[root_id] = name
        store.session_writes = [r for r in store.session_writes if r != root_id] + ([root_id] if write_files else [])


def _own_worktree(req: Request) -> bool:
    """Whether ``req``'s path is its own worktree or inside it (not under .git): the restricted
    preset's files, never the owner's checkout or another of the session's."""
    from brindle.restricted_shell import names_git_metadata

    if not req.path or not req.worktree:
        return False
    real, root = _realpath(req.path), os.path.realpath(req.worktree)
    if real == root:
        return req.kind == "read"
    rel = _inside(real, root)
    return bool(rel) and not names_git_metadata(rel)


# The shell commands a restricted session may use to read or list files, as a positive list. Each is
# (flags that take nothing, options that take a value, whether its first operand is a pattern);
# only these single letters are understood (no long options, no recursion, no following links) and
# every file operand must be a literal name or a pattern whose every match is inside the worktree.
# Anything else a file reader or lister is asked to do is refused (_shell_reads_outside).
_SHELL_READERS: dict[str, tuple[str, str, bool]] = {
    "cat": ("nbsAET", "", False), "tac": ("", "", False), "rev": ("", "", False), "nl": ("", "", False),
    "head": ("qv", "nc", False), "tail": ("qv", "nc", False), "wc": ("lwcmL", "", False),
    "ls": ("1aAlhdtrSFGp", "", False), "sort": ("nrufbdhV", "", False), "uniq": ("cdui", "", False),
    "cut": ("s", "dfc", False), "grep": ("nilcwvoxFEHhsqLI", "emABC", True),
    "egrep": ("nilcwvoxFHhsqLI", "emABC", True), "fgrep": ("nilcwvoxHhsqLI", "emABC", True),
}
# Programs that list names, not contents, besides those of NAME_ONLY that only handle text.
_LISTERS = frozenset({"ls", "tree", "find", "du", "df", "stat", "realpath", "readlink", "fd", "fdfind"})
# git add/commit: the long flags and the short letters a restricted session may give them (a message
# with -m, paths); any other option, such as -F or --template, reads a file and is refused.
_GIT_LOCAL_FLAGS = frozenset({"--all", "--amend", "--no-edit", "--no-verify", "--allow-empty", "--quiet",
                              "--verbose", "--signoff", "--dry-run", "--update", "--"})
_GIT_LOCAL_LETTERS = "aAsnqvu"
_FIND_TESTS = ("-name", "-iname", "-type", "-maxdepth", "-mindepth")


def _shell_reads_outside(req: Request) -> bool:
    """Whether a shell command is not one a restricted session may run for reading or listing
    files, by what the session may touch: the commands of _SHELL_READERS (and find with -name,
    -iname, -type, -maxdepth, -mindepth; sed -n with a print script; git add and commit with a
    message and paths) used only with the options they list and with file operands that are
    literal names or patterns every match of which is inside its own worktree (_own_worktree,
    through symlinks). Any other file reader or lister, option or operand that can't be read exactly
    (a variable, a pattern with a POSIX class, one matching too much) is refused, as the Read
    path tool refuses a file outside the worktree. A command none of this concerns passes."""
    from brindle.native.permissions import _simple_commands

    parsed = _simple_commands(req.command or "")
    cwd = req.cwd or req.worktree

    def inside(word: str) -> bool:
        """``word`` is a literal name, or a pattern, whose every match is in the worktree."""
        # A bare "-" is stdin to some programs and a file name to others (ls -): checked as a name.
        if any(c in word for c in "$`") or any(m in word for m in ("[:", "[=", "[.")):
            return False
        names = _expanded(req, word)
        if names is None or any(name.startswith("-") and name != "-" and not word.startswith("-") for name in names):
            return False    # or a match the program would read as an option (-fscript), not a file
        return all(
            _own_worktree(replace(req, kind="read", command=None, path=os.path.join(cwd, name))) for name in names)

    def operands(args: list[str], flags: str, values: str, pattern_first: bool) -> list[str] | None:
        """The file operands of ``args`` read with the options given, or None for an unsupported form."""
        found, i, patterned, ended = [], 0, False, False
        while i < len(args):
            arg = args[i]
            i += 1
            if ended or arg == "-" or not arg.startswith("-"):
                found.append(arg)
            elif arg == "--":
                ended = True
            elif arg.startswith("--"):
                return None
            elif re.fullmatch(r"-\d+", arg) and values:    # head -5
                continue
            else:
                for n, letter in enumerate(arg[1:], 1):
                    if letter in flags:
                        continue
                    if letter not in values:
                        return None
                    patterned = patterned or letter == "e"
                    if n == len(arg) - 1:    # its value is the next word
                        if i >= len(args):
                            return None
                        i += 1
                    break
        if pattern_first and not patterned:
            if not found:
                return None
            found = found[1:]
        return found

    def git_paths(gargs: list[str]) -> list[str] | None:
        """The paths of a git add or commit that uses only the supported options, else None."""
        paths, i = [], 0
        while i < len(gargs):
            arg = gargs[i]
            i += 1
            if arg in _GIT_LOCAL_FLAGS:
                continue
            if arg.startswith("--message="):
                continue
            if arg == "--message" or re.fullmatch(r"-[%s]*m" % _GIT_LOCAL_LETTERS, arg):
                if i >= len(gargs):
                    return None
                i += 1    # the message is the next word
            elif re.fullmatch(r"-[%s]*(m.*)?" % _GIT_LOCAL_LETTERS, arg) and arg != "-":
                continue    # flags, or flags then -m with its message attached
            elif arg.startswith("-"):
                return None
            else:
                paths.append(arg)
        return paths

    for words, _after in parsed or []:
        program, args = os.path.basename(words[0]), words[1:]
        if program == "git":
            for sub, gargs in _git_calls(shlex.join(words)):
                if sub in ("add", "commit"):
                    paths = git_paths(gargs)
                    if paths is None or not all(inside(p) for p in paths):
                        return True
            continue
        if program == "find":
            paths = list(itertools.takewhile(lambda a: not a.startswith("-"), args))
            tests, j = args[len(paths):], 0
            while j < len(tests):
                if tests[j] == "-print":
                    j += 1
                elif tests[j] in _FIND_TESTS and j + 1 < len(tests):
                    j += 2
                else:
                    return True    # any other test or action (-L, -newer, -exec, -follow ...) is unsupported
            if not all(inside(p) for p in paths):
                return True
            continue
        if program == "sed":
            if args[:1] != ["-n"] or len(args) < 2 or not _sed_readonly(args[:2]) or "-e" in args[:2]:
                return True
            # GNU sed takes options after its operands too (-f/script): none is supported there.
            if any(f.startswith("-") and f != "-" for f in args[2:]) or not all(inside(f) for f in args[2:]):
                return True
            continue
        from_files = frozenset(READONLY_PROGRAMS) | _LISTERS | {"awk", "jq", "yq", "rg", "diff", "tree"}
        if program not in from_files - (NAME_ONLY - _LISTERS) - {"tr"} and program not in _SHELL_READERS:
            continue
        supported = _SHELL_READERS.get(program)
        files = operands(args, *supported) if supported else None
        if files is None or not all(inside(f) for f in files):
            return True
    return False


def restricted_never(req: Request, write_files: bool) -> Decision | None:
    """The deny for what the restricted preset never allows, whatever is answered, or None:
    files outside the worktree, writes it wasn't given, a push, a merge, a deploy (DEPLOY_WORDS,
    DEPLOY_COMMANDS), an install, a network fetch and MCP tools other than RESTRICTED_MCP_TOOLS."""
    def never(what: str) -> Decision:
        return Decision("deny", f"the restricted preset never allows {what}",
                        _seed("d-restricted-never", req.kind, what, "exact", "deny"))

    if req.kind in PATH_KINDS:
        if not _own_worktree(req):
            return never("a file outside its worktree")
        if req.kind != "read" and not write_files:
            return never("writing files: the request did not ask to")
        return None
    if req.kind == "fetch":
        return never("a network fetch")
    if req.kind == "mcp":
        return None if _restricted_tool(req.tool) else never("an MCP tool other than brindle's own read-only ones")
    if req.kind != "bash" or not req.command:
        return None
    from brindle import permission_groups, restricted_shell

    command = req.command
    # Forms that move or multiply what the operand check reads, or change what git or another program runs.
    if (what := restricted_shell.refusal(command, cwd=req.cwd or req.worktree, worktree=req.worktree)) is not None:
        return never(what)
    if _shell_reads_outside(req):
        return never("a file outside its worktree")
    for sub, args in _git_calls(command, loose=True):
        if sub == "push":
            return never("a push")
        if sub == "merge":
            return never("a merge")
        if sub in GIT_NETWORK or sub == "remote" and args[:1] == ["update"]:
            return never("a network fetch")
    if any(words[1:3] == ["pr", "merge"] for words in _program_invocations(command, "gh", loose=True)):
        return never("a merge")
    if DEPLOY_WORDS.search(command):
        return never("a deploy")
    for program, subs in DEPLOY_COMMANDS.items():
        for words in _program_invocations(command, program, loose=True):
            if subs is None or any(w in subs for w in words[1:3]):
                return never("a deploy")
    for program in (*permission_groups.INSTALLERS, "python", "python3"):
        for words in _program_invocations(command, program, loose=True):
            pip = program.startswith("python") and words[1:4] == ["-m", "pip", "install"]
            if pip or permission_groups._installs(os.path.basename(words[0]), words):
                return never("installing packages")
    for program in NETWORK_PROGRAMS:
        if _program_invocations(command, program, loose=True):
            return never("a network fetch")
    for words in _program_invocations(command, "rsync", loose=True):
        if any(":" in w and not w.startswith("-") for w in words[1:]):
            return never("a network fetch")
    return None


def _restricted_tool(tool: str) -> bool:
    for prefix in ("mcp__brindle__", "mcp_brindle_"):
        if tool.startswith(prefix):
            return tool[len(prefix):] in RESTRICTED_MCP_TOOLS
    return False


def _strictest(*answers: Decision) -> Decision:
    order = {"allow": 0, "ask": 1, "deny": 2}
    return max(answers, key=lambda d: order[d.decision])


def restricted_decision(req: Request, *, checks: list[str] | None, write_files: bool) -> Decision:
    """The restricted preset's own answer: the never list, then its rules and capability
    groups (permission_groups.preset_groups), then ask for what nothing covers. No saved action
    is weighed."""
    from brindle import permission_groups

    denied = restricted_never(req, write_files)
    if denied is not None:
        return denied
    if req.kind == "mcp":
        return Decision("allow", "one of brindle's own read-only tools, which the restricted preset allows")
    # A Team chat read beyond the request (chat_read) is the "other" request the restricted lead may ask
    # the owner for, once: no capability group's deny applies to it, so the preset's unmatched ask does.
    # Its rules (denies) and every other request keep the preset's groups.
    groups = {} if _team_chat_ask(req) else permission_groups.preset_groups(RESTRICTED)
    answer = _decide(req, checks=checks, rules=restricted_rules(write_files), unmatched="ask", session=None,
                     saved=[], spend=False, groups=groups)
    # A commit can run hooks the session wrote. Inspect every invocation since an
    # allowed prefix such as git add can cover the whole compound command.
    if (write_files and answer.decision == "allow" and req.kind == "bash"
            and any(sub == "commit" for sub, _ in _git_calls(req.command, loose=True))):
        return Decision("ask", "git commit can run hooks from the writable worktree", RESTRICTED_ASK)
    return answer


def _team_chat_ask(req: Request) -> bool:
    """Whether ``req`` is a request :func:`chat_read` builds."""
    return req.provider == "team-chat" and req.kind == "other" and req.tool.startswith(CHAT_READ + ":")


def _once_only(answer: Decision) -> Decision:
    """An ask under a session preset: the person's alone, and approvable only once."""
    reason = answer.reason if answer.reason.endswith("asking the user") else answer.reason + "; asking the user"
    return Decision("ask", reason + " (once only, under the restricted preset)", RESTRICTED_ASK,
                    (RESTRICTED_ASK, *(r for r in answer.asks if r is not RESTRICTED_ASK)))


def _decide_session_preset(req: Request, preset: tuple[str, bool], *, checks: list[str] | None,
                           rules: list[Rule] | None, session: str, saved: list[SavedAction] | None,
                           spend: bool) -> Decision:
    """decide for a session under a session preset: the stricter of the preset's own answer and
    the caller's own deny and ask rules (no allow from elsewhere applies). An ask is settled only
    by the person's one-time approval of exactly this request (_once_approval)."""
    _name, write_files = preset
    own = restricted_decision(req, checks=checks, write_files=write_files)
    if own.decision == "deny":
        return own
    rules = all_rules(req.repo_root or None) if rules is None else rules
    kept = [r for r in rules if r.decision in ("deny", "ask")]
    caller = _decide(req, checks=checks, rules=kept, unmatched="allow", session=None, saved=[], spend=False,
                     groups={})
    answer = _strictest(own, caller)
    if answer.decision != "ask":
        return answer
    once = _once_approval(req, saved, session)
    if once is not None and (not spend or spend_saved_use(once.id)):
        return Decision("allow", "the person approved this exact request once", RESTRICTED_ASK, saved=once.id)
    return _once_only(answer)


# -- providers: Claude Code ------------------------------------------------------------------

CLAUDE_KINDS = {
    "Read": "read", "Glob": "read", "Grep": "read", "LS": "read", "NotebookRead": "read",
    "Write": "write",
    "Edit": "edit", "MultiEdit": "edit", "NotebookEdit": "edit",
    "Bash": "bash", "PowerShell": "bash",
    "WebFetch": "fetch", "WebSearch": "fetch",
}
# An MCP tool's name (mcp__<server>__<tool>), as a Claude Code hook matcher regex.
MCP_TOOL_PATTERN = "mcp__.*"


def chat_read(verb: str, args: dict, worktree: str, repo_root: str, agent: str) -> Request:
    """The request a session started for a work request makes to read Team chat beyond that request
    (spec.md 5.12): kind ``other``, its tool ``chat/read:<verb>:<its arguments as sorted JSON>``, so the
    owner's one-time allow covers exactly that read."""
    return Request("team-chat", "other", f"{CHAT_READ}:{verb}:{json.dumps(args, sort_keys=True)}", cwd=worktree,
                   worktree=worktree, repo_root=repo_root, agent=agent)


def from_claude(payload: dict, worktree: str = "", repo_root: str = "", agent: str = "") -> Request | None:
    """Claude Code's PermissionRequest payload as a Request; None when it
    names no tool (nothing to decide)."""
    tool = payload.get("tool_name")
    if not isinstance(tool, str) or not tool:
        return None
    ti = payload.get("tool_input")
    ti = ti if isinstance(ti, dict) else {}
    cwd = str(payload.get("cwd") or worktree or "")
    kind = "mcp" if tool.startswith("mcp__") else CLAUDE_KINDS.get(tool, "other")
    command = path = url = None
    if kind == "bash":
        command = ti.get("command") if isinstance(ti.get("command"), str) else None
    elif kind in PATH_KINDS:
        raw = ti.get("file_path") or ti.get("notebook_path") or ti.get("path")
        if raw is None and tool in ("Glob", "Grep", "LS"):
            raw = cwd  # searches the working directory
        if isinstance(raw, str) and raw:
            raw = os.path.expanduser(raw)
            path = raw if os.path.isabs(raw) else os.path.join(cwd or os.getcwd(), raw)
    elif kind == "fetch":
        url = ti.get("url") if isinstance(ti.get("url"), str) else None
    return Request("claude", kind, tool, cwd, worktree, repo_root, command, path, url, agent)


def claude_output(decision: Decision) -> dict | None:
    """What Claude Code's PermissionRequest hook prints; None (no output)
    for ask, so the normal prompt is shown."""
    if decision.decision not in ("allow", "deny"):
        return None
    return {"hookSpecificOutput": {
        "hookEventName": "PermissionRequest",
        "decision": {"behavior": decision.decision, "message": f"brindle: {decision.reason}"},
    }}


def claude_answer(answer: str, suggestions: list | None = None) -> dict:
    """What the PermissionRequest hook prints for the person's answer from
    the app: allow_once, allow_always (with Claude Code's own suggested
    updates, which it then applies as if picked in its prompt) or deny; or
    the worker's supervisor's, supervisor_allow or supervisor_deny
    (brindle.permission_routing)."""
    if answer == "deny":
        decision: dict = {"behavior": "deny", "message": "brindle: the person denied this in the brindle app"}
    elif answer == "supervisor_deny":
        decision = {"behavior": "deny", "message": "brindle: your supervisor denied this"}
    else:
        decision = {"behavior": "allow"}
        if answer == "allow_always" and suggestions:
            decision["updatedPermissions"] = suggestions
    return {"hookSpecificOutput": {"hookEventName": "PermissionRequest", "decision": decision}}


def persistent_suggestions(suggestions: object) -> list | None:
    """Claude Code's suggested updates that persist an allow rule (addRules),
    nothing else: "Allow always" must not switch the session into a mode like
    acceptEdits, nor only open a directory for the session. None when no such
    rule is suggested (brindle's own exact rule is offered then)."""
    if not isinstance(suggestions, list):
        return None
    kept = [u for u in suggestions
            if isinstance(u, dict) and u.get("type") == "addRules" and u.get("behavior", "allow") == "allow"
            and u.get("rules") and u.get("destination") != "session"]
    return kept or None


def request_digest(request: str, suggestions: str | None) -> str:
    """The exact request (its recorded JSON) and suggested rule a person was
    shown: the app's answer carries it, and the daemon hands the waiting
    hook only an answer to the digest the hook registered for its own
    request (brindle.daemon.holds), so a stored request changed while it
    waits gets no answer."""
    return hashlib.sha256(json.dumps([request, suggestions]).encode()).hexdigest()


def describe_updates(updates: list) -> str:
    """Claude Code's permission updates in a line: "allow Bash(npm test:*) (localSettings)"."""
    parts = []
    for u in updates:
        if not isinstance(u, dict):
            continue
        if u.get("type") in ("addRules", "replaceRules"):
            rules = [f"{r.get('toolName')}({r['ruleContent']})" if r.get("ruleContent") else str(r.get("toolName"))
                     for r in u.get("rules") or [] if isinstance(r, dict)]
            text = f"{u.get('behavior', 'allow')} {', '.join(rules)}"
        elif u.get("type") == "addDirectories":
            text = "access to " + ", ".join(map(str, u.get("directories") or []))
        elif u.get("type") == "setMode":
            text = f"permission mode {u.get('mode')}"
        else:
            text = str(u.get("type"))
        parts.append(text + (f" ({u['destination']})" if u.get("destination") else ""))
    return "; ".join(parts)


# -- providers: Codex -------------------------------------------------------------------------
#
# Codex's PermissionRequest hook (see brindle.codex_hook for how it's installed)
# gets {session_id, turn_id, cwd, tool_name, tool_input, ...}: tool_name is
# "Bash", "apply_patch" or "mcp__<server>__<tool>", and both Bash and
# apply_patch carry their text in tool_input.command. It has no tool_use_id,
# so an asked request can't be paired with the PostToolUse that follows it:
# brindle doesn't learn from Codex approvals.

CODEX_PATCH_FILE = re.compile(r"^\*\*\* (Add|Update|Delete) File: (.+?)\s*$", re.M)
CODEX_PATCH_MOVE = re.compile(r"^\*\*\* Move to: (.+?)\s*$", re.M)
CODEX_PATCH_KINDS = {"Add": "write", "Update": "edit", "Delete": "write"}
CODEX_PATCH_MARKERS = ("*** Begin Patch", "*** End Patch", "*** End of File")


def _codex_patch_accounted(patch: str) -> bool:
    """Every line that looks like a patch header ("***" after any leading
    whitespace) is exactly one brindle reads. Codex's own reader may accept a
    looser header (indented, other case); brindle then can't know every file."""
    for line in patch.splitlines():
        if not line.lstrip().startswith("***"):
            continue
        bare = line.rstrip()
        if bare in CODEX_PATCH_MARKERS or CODEX_PATCH_FILE.fullmatch(bare) or CODEX_PATCH_MOVE.fullmatch(bare):
            continue
        return False
    return True


def _abs_path(raw: str, cwd: str) -> str:
    raw = os.path.expanduser(raw)
    return raw if os.path.isabs(raw) else os.path.join(cwd or os.getcwd(), raw)


def _codex_text(value: object) -> str | None:
    if isinstance(value, str):
        return value
    if isinstance(value, list) and value and all(isinstance(v, str) for v in value):
        return shlex.join(value)
    return None


def from_codex(payload: dict, worktree: str = "", repo_root: str = "", agent: str = "") -> list[Request] | None:
    """Codex's PermissionRequest payload as Requests: one, or one per file an
    apply_patch touches; None when it names no tool."""
    tool = payload.get("tool_name")
    if not isinstance(tool, str) or not tool:
        return None
    ti = payload.get("tool_input")
    cwd = str(payload.get("cwd") or worktree or "")
    base = dict(provider="codex", tool=tool, cwd=cwd, worktree=worktree, repo_root=repo_root, agent=agent)
    if tool.startswith("mcp__"):
        return [Request(kind="mcp", **base)]
    command = _codex_text(ti.get("command") if isinstance(ti, dict) else ti)
    if tool == "Bash":
        return [Request(kind="bash", command=command, **base)]
    if tool == "apply_patch":
        patch = command
        if isinstance(ti, dict) and isinstance(ti.get("command"), list) and ti["command"]:
            patch = ti["command"][-1] if isinstance(ti["command"][-1], str) else None
        return _patch_requests(patch, cwd, base)
    return [Request(kind="other", **base)]


def _patch_requests(patch: str | None, cwd: str, base: dict) -> list[Request]:
    """One Request per file an apply_patch touches."""
    files = [(CODEX_PATCH_KINDS[m.group(1)], m.group(2)) for m in CODEX_PATCH_FILE.finditer(patch or "")]
    files += [("write", m.group(1)) for m in CODEX_PATCH_MOVE.finditer(patch or "")]
    out = list(dict.fromkeys((k, _abs_path(f, cwd)) for k, f in files))
    reqs = [Request(kind=k, path=path, **base) for k, path in out]
    if not files or not _codex_patch_accounted(patch or ""):
        # An unknown file prevents allow, but must not erase a known deny.
        reqs.append(Request(kind="edit", **base))
    return reqs


def decide_all(reqs: list[Request] | None, *, checks: list[str] | None = None,
               rules: list[Rule] | None = None, spend: bool = False, **context) -> Decision:
    """One answer for several requests (an apply_patch touching several
    files): deny if any is denied, allow only if every one is allowed, else
    ask. ``spend``: as decide's, but the call runs once however many files it
    touches, so each saved action that settles any of them spends one use,
    and only once all are allowed. ``context``: decide's other keyword
    arguments (session ...)."""
    if not reqs:
        return Decision("ask", "brindle couldn't read the request")
    if len(reqs) == 1:
        return decide(reqs[0], checks=checks, rules=rules, spend=spend, **context)
    decisions = [decide(r, checks=checks, rules=rules, **context) for r in reqs]
    for d in decisions:
        if d.decision == "deny":
            return d
    if all(d.decision == "allow" for d in decisions):
        grants = list(dict.fromkeys(d.saved for d in decisions if d.saved))
        for id_ in grants if spend else ():
            if not spend_saved_use(id_):     # its last use went meanwhile
                return Decision("ask", f"your saved action {id_} has no uses left; asking the user")
        # A saved action that settled any one of them settled the whole (it would ask without it).
        return Decision("allow", f"every one of {len(decisions)} files is allowed",
                        saved=grants[0] if grants else None)
    return next(d for d in decisions if d.decision == "ask")


TERMINAL_INPUT = ("typing into a running process (write_stdin) isn't checked by brindle's policy, so it isn't "
                  "sent. Run what you need as one command instead (bash -c '...', python -c '...', a script), "
                  "with its input given up front (a file, a heredoc or a pipe)")


def codex_terminal_input(payload: dict) -> bool:
    """Whether Codex's PermissionRequest is for input to a process already
    running (its write_stdin tool, which never runs PreToolUse): non-empty
    characters, or ones brindle can't read. An empty poll (only reading the
    output) types nothing."""
    ti = payload.get("tool_input")
    ti = ti if isinstance(ti, dict) else {}
    if payload.get("tool_name") != "write_stdin" and "chars" not in ti:
        return False
    chars = ti.get("chars")
    return not isinstance(chars, str) or chars != ""


CODEX_PRE_TOOL_UNCHECKED = ("brindle couldn't check this call against the permission policy, so it doesn't "
                            "run; try again, and if it keeps failing tell your supervisor (send_message)")


def codex_pre_tool_output(decision: Decision | None) -> dict | None:
    """What Codex's PreToolUse hook prints: only a deny (Codex can't ask from
    PreToolUse, and an allow is left to its own approvals); None otherwise.
    None for ``decision`` is a check that couldn't finish: Codex would run the
    call on no answer, with nothing after it to stop it, so that's a deny too."""
    if decision is None:
        decision = Decision("deny", CODEX_PRE_TOOL_UNCHECKED)
    if decision.decision != "deny":
        return None
    reason = decision.reason
    if not reason.startswith(("brindle ", "brindle:")):
        reason = f"brindle: {reason}"
    return {"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "deny",
                                   "permissionDecisionReason": reason}}


def codex_output(decision: Decision) -> dict | None:
    """What Codex's PermissionRequest hook prints; None (no output) for ask.
    Codex's schema requires hookEventName and fails closed on unknown fields."""
    if decision.decision == "allow":
        return {"hookSpecificOutput": {"hookEventName": "PermissionRequest",
                                       "decision": {"behavior": "allow"}}}
    if decision.decision == "deny":
        return {"hookSpecificOutput": {"hookEventName": "PermissionRequest",
                                       "decision": {"behavior": "deny", "message": f"brindle: {decision.reason}"}}}
    return None


# -- providers: OpenCode -----------------------------------------------------------------------
#
# brindle's OpenCode plugin (brindle.opencode) asks for a decision from its
# tool.execute.before hook, which runs for every tool call: {tool, args}.
# Only a deny is acted on (the hook throws); allow and ask leave the call to
# OpenCode's own permission config.

OPENCODE_KINDS = {
    "read": "read", "glob": "read", "grep": "read", "list": "read",
    "write": "write", "edit": "edit", "patch": "edit", "multiedit": "edit",
    "bash": "bash", "webfetch": "fetch",
}


def unread(req: Request) -> bool:
    """Whether ``req`` is missing what a rule would match it on: a patch whose files
    couldn't all be read, a command or a URL. Where nothing covers it the store may
    run it, so a caller with no prompt after it mustn't take that answer."""
    return not {"bash": req.command, "fetch": req.url}.get(req.kind, req.path if req.kind in PATH_KINDS else True)


def from_opencode(payload: dict, worktree: str = "", repo_root: str = "", agent: str = "") -> list[Request] | None:
    """The plugin's {tool, args} as Requests (one per file an ``apply_patch``
    touches); None when it names no tool."""
    tool = payload.get("tool")
    if not isinstance(tool, str) or not tool:
        return None
    args = payload.get("args")
    args = args if isinstance(args, dict) else {}
    cwd = str(payload.get("cwd") or worktree or "")
    if tool == "apply_patch":   # what OpenCode gives GPT-5/Codex models in place of edit and write
        patch = args.get("patchText") if isinstance(args.get("patchText"), str) else None
        return _patch_requests(patch, cwd, dict(provider="opencode", tool=tool, cwd=cwd,
                                                worktree=worktree, repo_root=repo_root, agent=agent))
    kind = OPENCODE_KINDS.get(tool, "other")
    command = path = url = None
    if kind == "bash":
        if isinstance(args.get("workdir"), str) and args["workdir"]:
            cwd = _abs_path(args["workdir"], cwd)
        command = args.get("command") if isinstance(args.get("command"), str) else None
    elif kind in PATH_KINDS:
        raw = args.get("filePath") or args.get("path")
        if raw is None and tool in ("glob", "grep", "list"):
            raw = cwd  # searches the working directory
        if isinstance(raw, str) and raw:
            path = _abs_path(raw, cwd)
    elif kind == "fetch":
        url = args.get("url") if isinstance(args.get("url"), str) else None
    return [Request("opencode", kind, tool, cwd, worktree, repo_root, command, path, url, agent)]


# -- providers: Antigravity (agy) --------------------------------------------------------------
#
# agy's PreToolUse hook gets {toolCall: {name, args}, stepIdx, conversationId,
# workspacePaths, ...}; tool arguments are CamelCase, and agy's own transcripts
# show some string values JSON-encoded a second time ("\"npm test\""), so
# both are accepted. agy ignores a hook's "allow" (upstream bug
# google-antigravity/antigravity-cli#1053) and treats a missing answer as a
# deny, so the hook only ever answers deny or ask, and brindle mirrors its allow
# rules into agy's own settings instead (brindle.antigravity.sync_permissions).
# PreToolUse runs for every tool call, not only for one agy would prompt for,
# so a PostToolUse after it doesn't mean the person approved anything: brindle
# doesn't learn from agy.

AGY_KINDS = {
    "run_command": "bash",
    "view_file": "read", "view_file_outline": "read", "list_dir": "read", "grep_search": "read",
    "find_by_name": "read", "codebase_search": "read", "read_file": "read",
    "write_to_file": "write", "create_file": "write", "write_file": "write", "delete_file": "write",
    "replace_file_content": "edit", "multi_replace_file_content": "edit", "edit_file": "edit",
    "read_url_content": "fetch", "search_web": "fetch",
    "call_mcp_tool": "mcp",
}
AGY_PATH_ARGS = ("AbsolutePath", "TargetFile", "DirectoryPath", "SearchPath", "SearchDirectory",
                 "FilePath", "File", "Path")


def _agy_arg(args: dict, name: str) -> str | None:
    value = args.get(name)
    if not isinstance(value, str) or not value:
        return None
    if len(value) >= 2 and value[0] == value[-1] == '"':
        try:
            decoded = json.loads(value)
        except ValueError:
            decoded = None
        if isinstance(decoded, str):
            return decoded
    return value


def from_agy(payload: dict, worktree: str = "", repo_root: str = "", agent: str = "") -> Request | None:
    """agy's PreToolUse payload as a Request; None when it names no tool."""
    call = payload.get("toolCall")
    if not isinstance(call, dict):
        return None
    name = call.get("name")
    if not isinstance(name, str) or not name:
        return None
    args = call.get("args") if isinstance(call.get("args"), dict) else {}
    spaces = payload.get("workspacePaths")
    first = spaces[0] if isinstance(spaces, list) and spaces and isinstance(spaces[0], str) else ""
    cwd = _agy_arg(args, "Cwd") or first or worktree
    kind = "mcp" if name.startswith("mcp_") else AGY_KINDS.get(name, "other")
    tool, command, path, url = name, None, None, None
    if kind == "bash":
        command = _agy_arg(args, "CommandLine")
    elif kind in PATH_KINDS:
        raw = next((v for v in (_agy_arg(args, a) for a in AGY_PATH_ARGS) if v), None)
        path = _abs_path(raw, cwd) if raw else None
    elif kind == "fetch":
        url = _agy_arg(args, "Url")
    elif name == "call_mcp_tool":
        server, inner = _agy_arg(args, "ServerName"), _agy_arg(args, "ToolName")
        if server and inner:
            tool = f"mcp__{server}__{inner}"
    return Request("antigravity", kind, tool, cwd, worktree, repo_root, command, path, url, agent)


def agy_output(decision: Decision | None, req: Request | None = None,
               workspaces: list[str] | None = None) -> dict:
    """What agy's PreToolUse hook prints. Never empty: agy reads that as deny.

    A deny is a deny. Otherwise brindle answers what agy would do on its own,
    since agy has no "no opinion": "allow" for reading or writing a file
    inside one of its workspaces (agy does that without asking), else "ask"
    (agy prompts unless its own allow rules cover the call). agy currently
    ignores a hook's "allow" (google-antigravity/antigravity-cli#1053); once
    it doesn't, this still allows nothing agy wouldn't by default."""
    if decision is not None and decision.decision == "deny":
        return {"decision": "deny", "reason": f"brindle: {decision.reason}"}
    if (req is not None and req.kind in ("read", "write", "edit") and req.path
            and any(_inside(_realpath(req.path), w) for w in workspaces or [])):
        return {"decision": "allow", "reason": "brindle: a file in the workspace (agy's default)"}
    why = decision.reason if decision is not None else "no decision"
    return {"decision": "ask", "reason": f"brindle: {why}"}


# agy's own tools that act only on the conversation (tasks, messages to its
# subagents, questions to the person); a subagent's tool calls reach the hook
# themselves (checked on agy 1.3.2). Anything not listed here or mapped in
# AGY_KINDS is denied under agy_approvals "brindle", so a tool agy adds later
# starts out blocked.
AGY_CONVERSATION_TOOLS = frozenset({"manage_task", "send_message", "ask_question", "invoke_subagent"})
# Inside a workspace, but not files the agent may write without a rule: what
# brindle's hook and agy's settings are read from (.agents), what git runs
# (.git/hooks, config), and brindle's repo config (checks, rules).
AGY_PROTECTED_DIRS = (".agents", ".git", ".brindle")
NEEDS_APPROVAL = ("brindle runs this agent without approval prompts, and no rule allows this "
                  "({why}). If a simpler command would do (one command, no $(...), no "
                  "redirection) or a file tool (view_file, grep_search, list_dir) gets you what "
                  "you need, use that instead. Only if you still need this, {ask}, so the person "
                  "can allow it with `brindle permissions allow`.")
ASK_SUPERVISOR = "tell your supervisor with send_message what you need and why"
ASK_PERSON = "say what you need and why in your reply to the person running brindle"
# An explicit ask needs the person's answer, either through the app or a
# request-bound one-time approval from their terminal.
PERSON_DECIDES = ("this is the person's own call ({why}), and brindle runs this agent without approval "
                  "prompts, so it can't ask them here and refused it. Don't look for another way to do it. "
                  "Tell them what you need and why: they can approve the exact request from their terminal, or open "
                  "the brindle app and have you try it again, and it then waits in the app's Inbox for their answer.")
TOLD_SUPERVISOR = ("carry on with other work and retry it once your supervisor says it's allowed: "
                   "brindle has told your supervisor")


def _lexically_within(literal: str, root: str) -> bool:
    """``literal`` is ``root`` or under it as spelled, taking ``root`` as
    given or resolved (macOS's /tmp is /private/tmp), with nothing resolved
    in ``literal`` itself."""
    for r in {os.path.normpath(root), os.path.realpath(root)}:
        if literal == r or literal.startswith(r.rstrip(os.sep) + os.sep):
            return True
    return False


def _through_symlink(literal: str, roots: list[str]) -> bool:
    """Whether ``literal`` (absolute, normalized) passes through a symlink
    below one of ``roots``, the file itself included. A root's own symlinks
    (macOS's /tmp -> /private/tmp) don't count."""
    for root in {f(r) for r in roots if r for f in (os.path.normpath, os.path.realpath)}:
        rel = os.path.relpath(literal, root)
        if rel == ".." or rel.startswith(".." + os.sep) or rel == ".":
            continue
        prefix = root
        for part in rel.split(os.sep):
            prefix = os.path.join(prefix, part)
            if os.path.islink(prefix):
                return True
    return False


def _in_nested_root(p: str, root: str, roots: list[str], f) -> bool:
    """``p`` lies in another of ``roots`` that sits inside ``root`` (a worktree
    under its repo's .brindle/worktrees): its folders are judged against that
    root, where the worktree's own .agents/.git/.brindle are still protected."""
    for other in (f(o) for o in roots if o):
        if other != root and _lexically_within(other, root) and _lexically_within(p, other):
            return True
    return False


def _agy_protected(literal: str, real: str, roots: list[str]) -> bool:
    """Whether a write lands in a .agents/.git/.brindle folder under one of
    ``roots``, at any depth, ignoring case (macOS and Windows file systems
    do). Checked on the path as written and as resolved, and against each
    top-level protected folder resolved, so a symlink either way (a
    ``.agents`` that points elsewhere, or a path that points into one) is
    still caught."""
    names = {d.casefold() for d in AGY_PROTECTED_DIRS}
    if _through_symlink(literal, roots):
        return True  # where it really lands is not worth guessing at
    for root in (r for r in roots if r):
        for p, f in ((literal, os.path.normpath), (real, os.path.realpath)):
            r = f(root)
            if _in_nested_root(p, r, roots, f):
                continue
            rel = os.path.relpath(p, r)
            if rel != ".." and not rel.startswith(".." + os.sep):
                if names & {part.casefold() for part in rel.split(os.sep)}:
                    return True
        if _in_nested_root(real, os.path.realpath(root), roots, os.path.realpath):
            continue
        for d in AGY_PROTECTED_DIRS:
            target = os.path.realpath(os.path.join(root, d))
            if real == target or real.startswith(target + os.sep):
                return True
    return False


def _brindle_tools() -> set[str]:
    """brindle's MCP tools by their provider names: mcp_brindle_<tool>
    and mcp__brindle__<tool>. Exact names, so another
    server's tools (say a server named brindle_x) never count."""
    from brindle.antigravity import tool_names

    names = tool_names()
    return {f"mcp_brindle_{n}" for n in names} | {f"mcp__brindle__{n}" for n in names}


def agy_strict_ambiguity(payload: dict, worktree: str, anywhere: bool = False) -> str | None:
    """Why brindle can't be sure it reads an agy call the way agy will, or
    None. Under agy_approvals "brindle" such a call is denied rather than
    guessed at: a JSON-encoded value (brindle decodes it, agy may not), a
    relative or ~ path (agy may resolve it against something other than
    Cwd), more than one path, or a command run outside the worktree
    (``anywhere``: only a Cwd that isn't absolute, for an agent that may work
    elsewhere)."""
    call = payload.get("toolCall") if isinstance(payload, dict) else None
    args = call.get("args") if isinstance(call, dict) and isinstance(call.get("args"), dict) else {}
    for name in (*AGY_PATH_ARGS, "Cwd", "CommandLine"):
        raw = args.get(name)
        if isinstance(raw, str) and raw and _agy_arg(args, name) != raw:
            return f"{name} is JSON-encoded"
    paths = {args[a] for a in AGY_PATH_ARGS if isinstance(args.get(a), str) and args[a]}
    if len(paths) > 1:
        return "the call names more than one path"
    if any(not os.path.isabs(p) for p in paths):
        return "the call names a relative path"
    if any(".." in p.split("/") or ".." in p.split(os.sep) for p in paths):
        return "the path has a .. in it"  # resolved after a symlink, not as written
    cwd = args.get("Cwd")
    if call.get("name") == "run_command" and isinstance(cwd, str) and cwd:
        real, root = os.path.realpath(cwd), os.path.realpath(worktree)
        if not os.path.isabs(cwd) or (not anywhere and real != root and not _inside(real, worktree)):
            return "the command runs outside the worktree"
    return None


def agy_strict_output(decision: Decision | None, req: Request | None = None,
                      workspaces: list[str] | None = None,
                      protected_roots: list[str] | None = None,
                      readable: list[str] | None = None,
                      has_supervisor: bool = True, escalated: bool = False) -> dict:
    """agy's PreToolUse answer under ``agy_approvals: "brindle"``, where agy
    runs with --dangerously-skip-permissions: a hook's "ask" then runs the
    call without a prompt, so brindle answers allow or deny, never ask.
    Allowed: what a rule allows, a file inside a workspace (or the
    conversation's artifact folder, passed in ``workspaces``), a read
    inside one of ``readable``, brindle's own tools, and agy's
    conversation-only tools. Everything else is denied with a reason that
    tells the agent to try a simpler way, then ask its supervisor (or, with
    no supervisor, the person); ``escalated``, brindle tells the supervisor
    itself (brindle.antigravity._escalate)."""
    if decision is not None and decision.decision == "deny":
        return {"decision": "deny", "reason": f"brindle: {decision.reason}"}
    if decision is not None and decision.decision == "allow":
        return {"decision": "allow", "reason": f"brindle: {decision.reason}"}
    # An ask a rule asks for explicitly is the person's to decide: not even a
    # file in the workspace runs on agy's default then.
    explicit = decision is not None and decision.rule is not None and decision.rule.decision == "ask"
    if req is not None and not explicit:
        path = _realpath(req.path) if req.kind in PATH_KINDS and req.path else None
        # Protected wherever the workspaces list says the workspace is: the
        # anchors are brindle's own worktree and repo root.
        literal = os.path.normpath(req.path) if path else None
        protected = (path and req.kind != "read"
                     and _agy_protected(literal, path, protected_roots or []))
        # In the workspace as written, not only once resolved: a path that
        # gets there through a symlink outside it would skip the symlink walk.
        def within(roots: list[str] | None) -> bool:
            return any(r and _lexically_within(literal, r) and (path == os.path.realpath(r) or _inside(path, r))
                       for r in roots or [])

        if path and not protected and within(workspaces):
            return {"decision": "allow", "reason": "brindle: a file in the workspace"}
        if path and req.kind == "read" and within(readable):
            return {"decision": "allow", "reason": "brindle: reading agy's own instructions"}
        if req.kind == "mcp" and req.tool in _brindle_tools():
            return {"decision": "allow", "reason": "brindle: brindle's own tool"}
        if req.kind == "other" and req.tool in AGY_CONVERSATION_TOOLS:
            return {"decision": "allow", "reason": "brindle: acts only on the conversation"}
    why = decision.reason if decision is not None else "brindle couldn't read the request"
    why = why.removesuffix("; asking the user")  # nobody is asked here
    if explicit and not has_supervisor:
        return {"decision": "deny", "reason": "brindle: " + PERSON_DECIDES.format(why=why)}
    ask = TOLD_SUPERVISOR if escalated else ASK_SUPERVISOR if has_supervisor else ASK_PERSON
    return {"decision": "deny", "reason": "brindle: " + NEEDS_APPROVAL.format(why=why, ask=ask)}


def _allow_specs(rules: list[Rule], checks: list[str] | None) -> list[str]:
    """The bash allow rules and checks as uncovered_part's specs."""
    specs = [c.strip() for c in checks or []]
    for rule in rules:
        # A rule scoped to a repo, a time or with exceptions is only the policy's to weigh.
        if (rule.kind == "bash" and rule.decision == "allow" and rule.match.strip()
                and not (rule.repo_root or rule.expires is not None or rule.exclusions)):
            if rule.match_type == "exact":
                specs.append(rule.match.strip())
            elif rule.match_type == "prefix":
                specs.append(rule.match.strip() + ":*")
    return specs


def bash_grants(req: Request, rules: list[Rule], checks: list[str] | None = None,
                cd_root: str | None = None) -> list[str] | None:
    """The exact bash allows that would let ``req`` through allowlist_decision
    on a retry: one per simple command no rule covers yet. None when no exact
    allow can (``$(...)``, a redirection that writes, a heredoc, a word with
    spaces in it, a cd it can't vouch for, ...)."""
    from brindle.native.permissions import uncovered_part

    if req.kind != "bash" or not req.command:
        return None
    specs, grants = _allow_specs(rules, checks), []
    while (part := uncovered_part(specs, req.command, cd_root=cd_root)) is not None:
        if part in grants:
            return None  # granting it didn't cover it
        grants.append(part)
        specs.append(part)
    return grants


def allowlist_decision(req: Request | None, rules: list[Rule], checks: list[str] | None = None,
                       cd_root: str | None = None) -> Decision | None:
    """For a shell command no rule allows as a whole: allow it when every
    simple command in it (``a && b | c`` has three) is named by an exact or
    prefix bash allow rule or a check, the reading Claude Code's PreToolUse
    hook gives a profile's allowed_tools (brindle.agents.pre_tool_decision);
    a ``cd`` inside ``cd_root`` counts too. A rule denying any one part wins.
    None when neither applies, or for what uncovered_part can't vouch for
    (a redirection that writes a file, a heredoc, ...)."""
    from dataclasses import replace

    from brindle.native.permissions import _tokens, split_commands, uncovered_part

    if req is None or req.kind != "bash" or not req.command:
        return None
    restricted = _restriction_in_parts(req, checks=checks, rules=rules)
    if restricted is not None and restricted.decision == "deny":
        return restricted
    if restricted is not None:
        return None    # an ask, or syntax brindle can't check against one: the person's to decide
    # The shell rewrites an unquoted tilde word (``~/x``, ``a=~/x``,
    # ``a=b:~/x``) after this check; HEAD~1 stays a literal (see _tokens).
    if _tokens(req.command, word_pattern=_NO_TILDE) is None:
        return None
    if uncovered_part(_allow_specs(rules, checks), req.command, cd_root=cd_root) is not None:
        return None
    for part in split_commands(req.command):
        got = decide(replace(req, command=part), checks=checks, rules=rules, unmatched="ask", saved=[])
        if got.decision == "deny":
            return got
        if got.rule is not None and got.rule.decision == "ask":
            return None    # a part an ask rule covers is the person's to decide, whatever the profile allows
    return Decision("allow", "every part of the command is allowed by a rule or the profile's allowed_tools")


# -- matching ---------------------------------------------------------------------------------


def simple_argv(command: str | None) -> list[str] | None:
    """The words of a single simple command with no shell metacharacters,
    else None."""
    if not command or not SIMPLE_COMMAND.fullmatch(command):
        return None
    argv = command.split()
    return argv or None


def compound_parts(command: str) -> list[list[str]] | None:
    """The words of each simple command in a list joined only by ``&&``,
    ``;`` or ``|``, when unquoted word characters are plain text
    (SIMPLE_COMMAND; quoted or escaped characters are literal); else None.
    Nothing beyond those commands may run
    or write: no command substitution, backticks, subshell, process
    substitution, heredoc, input from a file (a read no read rule saw) or
    redirection other than an fd dup or output to /dev/null."""
    from brindle.native.permissions import _simple_commands, _tokens

    if "$(" in command or "`" in command:
        return None
    tokens = _tokens(command, word_pattern=SIMPLE_COMMAND)
    if tokens is None or any(is_op and "<" in text for is_op, text in tokens):
        return None
    parsed = _simple_commands(command)
    if not parsed or any(after not in COMPOUND_SEPARATORS for _, after in parsed):
        return None
    return [words for words, _ in parsed]


def _part_decision(req: Request, words: list[str], checks: list[str] | None,
                   rules: list[Rule], *, unresolved: list[str] | None = None) -> Decision:
    """One part of a compound command. A deny reads the words re-joined at
    every space, so a spaced word can't dodge it. An allow must see the
    words as the shell will run them: ``"./check --safe"`` is one word,
    a different program from ``./check --safe``. Words without spaces
    re-join to exactly that; a word with spaces can only fall in the
    arguments of a prefix rule whose words come before it. The same holds
    for literal metacharacters: re-parsing them without their quotes would
    mistake argument text for shell syntax. Unknown arguments may follow a
    literal allowed prefix, but cannot supply any word of that prefix."""
    from brindle.native.permissions import _joined

    req = replace(req, command=_joined(words))
    denied = _matching_restriction([req], checks, rules, [words])
    if denied is not None:
        return denied
    # (Not one that hands over code: deciding it reads it part by part, which brought us here.)
    if (not unresolved and all(SIMPLE_COMMAND.fullmatch(word) and " " not in word for word in words)
            and not _hands_code(words)):
        return decide(replace(req, command=" ".join(words)), checks=checks, rules=rules, unmatched="ask", saved=[])
    literal = list(itertools.takewhile(lambda word: word not in (unresolved or ()), words))
    # An allow vouches only for what it can see: where an unknown word (a
    # $(...)'s output, $x) may be what a deny or ask names, even one that may
    # match anywhere (*daemon.json*), no rule allows the part.
    if unresolved and any(_may_match_unknown(rule, req, literal, checks) for rule in rules
                          if rule.kind == "bash" and rule.decision in ("deny", "ask")
                          and rule.match_type in MATCH_TYPES):
        return Decision("ask", "a deny or ask rule could match a word only the run knows")
    for rule in rules:
        head = rule.match.split()
        if (rule.kind == "bash" and rule.decision == "allow" and rule.match_type == "prefix"
                and head and words[:len(head)] == head and _in_scope(rule, req, checks)
                and len(head) <= len(literal)
                and not (unresolved and _prefix_may_be_excluded(rule, req, literal, checks))):
            return Decision("allow", f"allowed by {rule.source} rule {rule.id} ({rule.describe()})", rule)
    return Decision("ask", "no rule allows it")


def _prefix_may_be_excluded(rule: Rule, req: Request, literal: list[str], checks: list[str] | None) -> bool:
    """Whether an exclusion could cover the part after its unknown words expand."""
    return any(_may_match_unknown(excluded, req, literal, checks) for excluded in rule.exclusions)


def _may_match_unknown(rule: Rule, req: Request, literal: list[str], checks: list[str] | None) -> bool:
    """Whether ``rule`` could match a part whose words after ``literal`` only
    the run knows: unless its fixed leading text and theirs diverge, it might."""
    # Nested exceptions may depend on unknown words too; don't use them to
    # dismiss the rule. Its kind, expiry and repository still apply.
    if not _in_scope(replace(rule, exclusions=()), req, checks):
        return False
    if rule.match_type not in MATCH_TYPES:
        return True
    known = " ".join(" ".join(literal).split())
    fixed = re.split(r"[*?\[]", rule.match, maxsplit=1)[0] if rule.match_type == "glob" else rule.match
    fixed = " ".join(fixed.split())
    return known.startswith(fixed) or fixed.startswith(known)


def _inside(path: str, root: str) -> str | None:
    """``path``'s location relative to ``root`` (both resolved), if inside."""
    if not root:
        return None
    # On Windows by paths.match_key: C:\Repo, c:/repo and \\?\C:\Repo are one folder.
    return pathkeys.below(path, os.path.realpath(root))


def _roots(req: Request) -> list[str]:
    return list(dict.fromkeys(r for r in (req.worktree, req.repo_root) if r))


def session_roots(req: Request) -> list[str]:
    """Every checkout ``req``'s session works in: its own worktree and repo,
    the session's own repo and each repo attached to it (session_repos of the
    asking agent's root agent), and the session's worktrees in them. Another
    session's repos stay out. Read from the database read-only; with no
    agent, or one brindle doesn't know, just ``req``'s own (_roots)."""
    import sqlite3

    from brindle.config import db_path

    roots = _roots(req)
    path = db_path()
    if not req.agent or not path.exists():
        return roots
    try:
        conn = sqlite3.connect(f"{path.as_uri()}?mode=ro", uri=True)
        try:
            root, seen = None, set()
            parent = req.agent
            while parent and parent not in seen:       # autopilot.root_of: the topmost ancestor
                seen.add(parent)
                row = conn.execute("SELECT id, parent_id FROM agents WHERE id=?", (parent,)).fetchone()
                if row is None:
                    break
                root, parent = row
            if root is None:
                return roots
            repos = [r for (r,) in conn.execute(
                "SELECT w.repo_root FROM agents a JOIN workspaces w ON w.id = a.workspace_id WHERE a.id=? "
                "UNION ALL SELECT repo_root FROM session_repos WHERE root_id=?", (root, root))]
            worktrees = conn.execute(
                "WITH RECURSIVE tree(id) AS (SELECT ? UNION SELECT a.id FROM agents a JOIN tree ON a.parent_id = tree.id) "
                "SELECT w.repo_root, w.path FROM agents a JOIN workspaces w ON w.id = a.workspace_id "
                "WHERE a.id IN (SELECT id FROM tree)", (root,)).fetchall()
        finally:
            conn.close()
    except sqlite3.Error:
        return roots
    wanted = {os.path.normpath(r) for r in repos}
    roots += repos + [p for repo, p in worktrees if os.path.normpath(repo) in wanted]
    return list(dict.fromkeys(os.path.normpath(r) for r in roots if r))


def _realpath(path: str) -> str:
    """os.path.realpath, or the absolute path where it can't resolve one:
    Windows refuses some (a device path's \\\\?\\GLOBALROOT\\Device: "the handle
    is invalid"), and a rule check never raises (a hook that fails says nothing)."""
    try:
        return os.path.realpath(path)
    except (OSError, ValueError):
        return os.path.abspath(path)


def path_candidates(req: Request, resolved_only: bool = False) -> list[str]:
    """The forms of ``req.path`` a rule may match. ``resolved_only`` (for
    allows) leaves out the name as given: a symlink under an allowed folder
    can lead anywhere, so only where the path really goes counts. Denies
    match either."""
    if not req.path:
        return []
    # On Windows /c/x (Git Bash), /cygdrive/c/x and /mnt/c/x may be C:\x or \c\x on the
    # current drive, whichever the tool reads: a deny meets both, and no allow either.
    drive = pathkeys.drive_form(req.path)
    if drive is not None and resolved_only:
        return []
    real = _realpath(req.path)
    given = os.path.join(_realpath(os.path.dirname(os.path.abspath(req.path))), os.path.basename(req.path))
    paths = [real] if resolved_only else [real, os.path.abspath(req.path), given]
    if drive is not None:
        paths += [_realpath(drive), os.path.abspath(drive)]
    out, roots = list(paths), session_roots(req)
    for p in paths:
        for root in roots:
            rel = _inside(p, root)
            if rel:
                out.append(rel)
    return list(dict.fromkeys(out))


def candidates(req: Request) -> list[str]:
    if req.kind == "bash":
        return [req.command.strip()] if req.command and req.command.strip() else []
    if req.kind in PATH_KINDS:
        return path_candidates(req)
    if req.kind == "fetch":
        return [req.url] if req.url else []
    return [req.tool] if req.tool else []


TRACKED_GIT_SECONDS = 5


def is_tracked(path: str | None, roots: list[str]) -> bool:
    """``path`` (symlinks resolved) is a regular file inside one of ``roots``,
    not under .git, and git tracks exactly that path there."""
    if not path:
        return False
    real = _realpath(path)
    if not os.path.isfile(real):
        return False
    for root in roots:
        rel = _inside(real, root)
        if not rel or ".git" in Path(rel).parts:
            continue
        try:
            res = spawn.read(
                ["git", "-C", os.path.realpath(root), "--literal-pathspecs", "ls-files", "-z", "--", rel],
                timeout=TRACKED_GIT_SECONDS)
        except (OSError, subprocess.SubprocessError):
            continue
        if res.returncode == 0 and rel.replace(os.sep, "/") in res.stdout.split("\0"):     # git's own spelling
            return True
    return False


# Every character the shell may cut a command at, quoted or not.
_SEPARATORS = r"[;&|\n()`]|\$\("


def _command_texts(command: str) -> list[str]:
    """``command`` cut at the shell's separators (``;&|``, newline,
    parentheses, backticks, ``$(``) that quoting leaves active: never inside
    single quotes, and inside double quotes only where a substitution opens
    or closes. A cut inside double quotes closes the quote and reopens it, so
    each text still reads as shell words. ``$'...'`` honours its backslash
    escapes, an unquoted ``#`` that starts a word comments out the rest of its
    line, and a heredoc body is cut at every separator with its quotes read as
    text. Unclosed quotes, heredocs and unreadable constructs fall back to
    cutting at every separator (_SEPARATORS), so they can't hide a command."""
    texts: list[str] = []
    text: list[str] = []
    stack: list[str] = []      # what is open: '"' (a double quote), "$(" or "`" (a substitution)
    heredocs: list[tuple[str, bool]] = []   # delimiter and whether <<- strips tabs

    def quoted() -> bool:
        return bool(stack) and stack[-1] == '"'

    def cut() -> None:
        if quoted():
            text.append('"')
        texts.append("".join(text))
        text.clear()

    def reopen() -> None:
        if quoted():
            text.append('"')

    i, n = 0, len(command)
    while i < n:
        c = command[i]
        if c == "\\":
            text.append(command[i:i + 2])
            i += 2
            continue
        if command.startswith("$'", i) and not quoted():
            m = re.compile(r"\$'(?:[^'\\]|\\.)*'", re.DOTALL).match(command, i)
            if m is None:
                return re.split(_SEPARATORS, command)
            text.append(m.group())
            i = m.end()
            continue
        if c == "'" and not quoted():
            j = command.find("'", i + 1)
            if j < 0:
                return re.split(_SEPARATORS, command)
            text.append(command[i:j + 1])
            i = j + 1
            continue
        if c == "#" and not quoted() and (i == 0 or command[i - 1] in " \t\n;&|()`"):
            j = command.find("\n", i)
            i = n if j < 0 else j      # the newline still cuts
            continue
        if command.startswith("$((", i):
            # Only skip numeric arithmetic with the required adjacent closing
            # pair. $((command); command) can instead run a subshell in $(...).
            # Names, substitutions and other unsupported syntax use the fallback.
            j, depth = i + 3, 2
            while j < n and depth > 1:
                if command[j] not in "0123456789 \t\n()+-*/%<>&|^~!?:=,":
                    return re.split(_SEPARATORS, command)
                if command[j] == "(":
                    depth += 1
                elif command[j] == ")":
                    depth -= 1
                j += 1
            if depth != 1 or command[j:j + 1] != ")":
                return re.split(_SEPARATORS, command)
            j += 1
            text.append(command[i:j])
            i = j
            continue
        if command.startswith("<<<", i) and not quoted():
            text.append("<<<")
            i += 3
            continue
        if command.startswith("<<", i) and not quoted():
            dash = command.startswith("<<-", i)
            j = i + (3 if dash else 2)
            while j < n and command[j] in " \t":
                j += 1
            start, quote, delimiter = j, "", []
            # A delimiter is a shell word with quote removal, not a \w+
            # identifier. Other quotes inside a quoted part are literal.
            while j < n:
                ch = command[j]
                if not quote and ch in " \t\n;&|<>()":
                    break
                if not quote and command.startswith("$'", j):
                    ansi = re.compile(r"\$'((?:[^'\\]|\\.)*)'", re.DOTALL).match(command, j)
                    if ansi is None:
                        return re.split(_SEPARATORS, command)
                    delimiter.append(_ansi_c(ansi.group(1)))
                    j = ansi.end()
                    continue
                if ch == "\\" and quote != "'":
                    if j + 1 == n:
                        return re.split(_SEPARATORS, command)
                    following = command[j + 1]
                    if not quote or following in '$`"\\\n':
                        if following != "\n":
                            delimiter.append(following)
                        j += 2
                        continue
                if ch == quote:
                    quote = ""
                elif not quote and ch in "'\"":
                    quote = ch
                else:
                    delimiter.append(ch)
                j += 1
            if quote or j == start:
                return re.split(_SEPARATORS, command)
            heredocs.append(("".join(delimiter), dash))
            text.append(command[i:j])
            i = j
            continue
        if c == "\n" and heredocs and not quoted():
            cut()
            i += 1
            for delimiter, dash in heredocs:
                end = i
                while end < n:
                    line_end = command.find("\n", end)
                    line_end = n if line_end < 0 else line_end
                    line = command[end:line_end]
                    end = min(line_end + 1, n)
                    # An unquoted heredoc folds backslash-newline before
                    # delimiter matching. Do not guess at physical boundaries
                    # when a continuation could join this line to the next.
                    if line.endswith("\\") and line_end < n:
                        return re.split(_SEPARATORS, command)
                    if (line.lstrip("\t") if dash else line) == delimiter:
                        break
                else:
                    return re.split(_SEPARATORS, command)
                texts.extend(re.split(_SEPARATORS, command[i:end]))
                i = end
            heredocs.clear()
            continue
        if command.startswith("$(", i):
            cut()
            stack.append("$(")
            i += 2
            continue
        if c == "`":
            cut()
            if stack and stack[-1] == "`":
                stack.pop()
            else:
                stack.append("`")
            reopen()
        elif c == '"':
            if quoted():
                stack.pop()
            else:
                stack.append('"')
            text.append(c)
        elif quoted():
            text.append(c)
        elif c == ")":
            cut()
            if stack and stack[-1] == "$(":
                stack.pop()
            reopen()
        elif c in ";&|\n(":
            cut()
        else:
            text.append(c)
        i += 1
    if stack or heredocs:
        return re.split(_SEPARATORS, command)
    texts.append("".join(text))
    return texts


def _segments(command: str) -> list[list[str]]:
    """Each simple command in ``command``, split at the shell's separators
    outside quotes (_command_texts), as words (best effort: only used to
    find things to deny)."""
    out = []
    for part in _command_texts(command):
        try:
            words = shlex.split(part)
        except ValueError:
            words = part.split()
        while words and re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*=.*", words[0]):
            words = words[1:]
        if words:
            out.append(words)
    return out


def _git_calls(command: str, loose: bool = False) -> list[tuple[str, list[str]]]:
    """(subcommand, its arguments) for every git invocation in ``command`` (see _git_invocations)."""
    return [(sub, args) for _, sub, args in _git_invocations(command, loose)]


def _runs_no_command(words: list[str]) -> bool:
    """Whether ``words`` is an audited reader without an option that runs another:
    its arguments are text (echo git push --force), never a command."""
    if not words or os.path.dirname(words[0]) not in ("", "/bin", "/usr/bin"):
        return False  # an arbitrary path named echo may itself be a launcher
    program = os.path.basename(words[0])
    if program == "git":
        args = words[1:]
        while args and args[0] in ("-C", "-c", "--no-pager"):
            args = args[2:] if args[0] in ("-C", "-c") else args[1:]
        return bool(args and (args[0] in READONLY_GIT and not any(
            a.startswith(GIT_UNSAFE_OPTIONS) for a in args[1:])
            or args[0] == "grep" and _grep_options_known(args[1:])))
    audited = READONLY_PROGRAMS.get(program)
    return audited is not None and not _has_option(words[1:], *audited)


def _program_invocations(command: str, program: str, loose: bool = False, *,
                         conservative: bool = False) -> list[list[str]]:
    """Commands headed by ``program``, including behind plain wrappers.

    Restrictions also inspect every matching word behind unknown launchers.
    An earlier operand with the same name must not hide the actual command.
    Audited readers' arguments remain data, and allows never use this fallback.
    ``conservative`` retains rm's legacy deny scan alongside the structured reader.
    """
    argv = simple_argv(command)
    if argv is not None:
        while argv and _ASSIGNMENT.match(argv[0]):
            argv = argv[1:]
        segments = [argv]
    else:
        reader = _PartReader(Request("", "bash", "", command=command))
        # rm's deny scan also handles heredoc continuations and arithmetic that
        # the structured reader may misinterpret or stop reading partway through.
        segments = _segments(command) if loose and conservative else []
        try:
            reader.read(command)
        except ValueError:
            # Keep recognizable invocations even when another part cannot be read.
            # The parser's scan still distinguishes arguments and heredoc data from code.
            reader.scan(command)
        segments.extend(part.words for part in reader.parts)
    calls = []
    for segment in segments:
        forms = _wrapped_forms(segment)
        words = next((w for w in forms if w and os.path.basename(w[0]) == program), None)
        if words is None and loose and not _runs_no_command(forms[-1]):
            calls.extend(forms[-1][i:] for i, w in enumerate(forms[-1]) if os.path.basename(w) == program)
        elif words is not None:
            calls.append(words)
    return calls


def _git_globals(args: list[str]) -> tuple[int, list[str]]:
    """Index of the subcommand and the ordered -C directories before it."""
    at, folders = 0, []
    while at < len(args) and args[at].startswith("-"):
        if args[at] == "-C" and at + 1 < len(args):
            folders.append(args[at + 1])
        at += 2 if args[at] in ("-C", "-c") else 1
    return at, folders


def _git_invocations(command: str, loose: bool = False) -> list[tuple[list[str], str, list[str]]]:
    """(its -C folders, subcommand, its arguments) for every git invocation.

    ``loose`` is only for deny/ask rules: see _program_invocations.
    """
    calls = []
    for words in _program_invocations(command, "git", loose):
        rest = words[1:]
        j, folders = _git_globals(rest)
        if j < len(rest):
            calls.append((folders, rest[j], rest[j + 1:]))
    return calls


def _is_force(arg: str) -> bool:
    return (arg.startswith(FORCE_OPTIONS)
            or bool(re.fullmatch(r"-[A-Za-z]*f[A-Za-z]*", arg)))


def _readonly_git(req: Request, argv: list[str]) -> bool:
    """Whether ``argv`` is a read-only git command: READONLY_GIT without unsafe
    or force options. ``-C`` may only name a checkout of the session
    (session_roots). Git grep is checked separately with its read paths."""
    if not argv or argv[0] != "git":
        return False
    args = argv[1:]
    if args[:1] == ["-C"]:
        if len(args) < 3:
            return False
        path = os.path.realpath(os.path.join(req.cwd or req.worktree, args[1]))
        if not any(path == os.path.realpath(root) or _inside(path, root) for root in session_roots(req)):
            return False
        args = args[2:]
    return bool(args and args[0] in READONLY_GIT
                and not any(a.startswith(GIT_UNSAFE_OPTIONS) or _is_force(a) for a in args[1:]))


def _git_search(req: Request, words: list[str]) -> tuple[Request, list[str]] | None:
    """A working-tree git grep, separately from the path-blind git preset.
    Revisions and magic pathspecs need Git's own interpretation; refuse them.
    Each pathspec glob is checked below its literal directory prefix, since
    unlike shell globs it can match at any depth. Keep other operands intact."""
    if words[0] != "git":
        return None
    args, cwd = words[1:], req.cwd or req.worktree
    while args:
        if args[0] == "--no-pager":
            args = args[1:]
        elif args[0] == "-C" and len(args) > 1:
            cwd = os.path.realpath(os.path.join(cwd, args[1]))
            args = args[2:]
        else:
            break
    if not args or args[0] != "grep" or not _grep_options_known(args[1:]):
        return None
    if not any(cwd == os.path.realpath(root) or _inside(cwd, root) for root in session_roots(req)):
        return None
    paths = _search_paths(args)
    if paths and ("--" not in args or paths != args[args.index("--") + 1:]):
        return None  # a positional argument before -- could name a revision
    if any(p.startswith(":") or "\\" in p for p in paths):
        return None
    scopes = []
    for path in paths:
        first = next((i for i, c in enumerate(path) if c in "*?["), None)
        if first is not None:
            # A wildcard followed by parent traversal can escape the literal
            # prefix; don't guess which directories Git will resolve it to.
            if ".." in path[first:].split("/"):
                return None
            path = os.path.dirname(path[:first]) or "."
        scopes.append(path)
    return replace(req, cwd=cwd), ["rg", "pattern", "--", *(scopes or ["."])]


# -- pushes -------------------------------------------------------------------------------------

# git push options that take a value as a separate word.
PUSH_VALUE_OPTIONS = ("-o", "--push-option", "--receive-pack", "--exec", "--repo")
PUSH_ALL_OPTIONS = ("--all", "--branches", "--mirror", "--tags")
UNKNOWN_REF = "?"   # a push whose source or destination the command doesn't say (its upstream's)
PUSH_AT = " @ "     # an ask key's "<source> → <destination> @ <remote>"


@dataclass(frozen=True)
class Push:
    """One ``git push`` as the command spells it: the remote, and the source
    and destination branch (UNKNOWN_REF where git's configuration or the
    checkout decides: no refspec, ``HEAD``, ``@{u}``, ``--all``). ``force``:
    a force flag or a ``+refspec``; ``delete``: it deletes the destination."""
    remote: str
    source: str
    destination: str
    force: bool = False
    delete: bool = False
    target_defaults: tuple[str, ...] = ()
    unnamed: bool = field(default=False, compare=False)    # its command left the branch out, or wrote HEAD

    def key(self) -> str:
        return f"{self.source}{PUSH_ARROW}{self.destination}{PUSH_AT}{self.remote}"


def _branch_name(ref: str) -> str:
    """A refspec side as a branch name, or UNKNOWN_REF when only git can tell
    which branch it means (HEAD, @{upstream}, a revision expression, or
    heads/main, which is main unless a branch has that whole name)."""
    if ref.startswith("heads/"):
        return UNKNOWN_REF
    ref = ref.removeprefix("refs/heads/")
    # A wildcard refspec (refs/heads/*) names a set of branches only git knows.
    if not ref or ref == "HEAD" or ref.startswith("@") or any(c in ref for c in "~^@{}*?["):
        return UNKNOWN_REF
    return ref


def push_calls(command: str, loose: bool = False) -> list[Push]:
    """Every ``git push`` in ``command``, one per refspec (``loose``: see _git_invocations)."""
    return [push for _, push in _pushes_with_folders(command, loose)]


def _pushes_with_folders(command: str, loose: bool = False) -> list[tuple[list[str], Push]]:
    """push_calls, each with the -C folders of its git invocation."""
    out = []
    for folders, sub, args in _git_invocations(command, loose):
        if sub != "push":
            continue
        positional, delete, force, everything, i = [], False, False, False, 0
        while i < len(args):
            a = args[i]
            if a in ("-d", "--delete"):
                delete = True
            elif _is_force(a):
                force = True
            elif a in PUSH_ALL_OPTIONS or a == "--prune":
                everything = True
            elif a in PUSH_VALUE_OPTIONS:
                i += 1
            elif not a.startswith("-"):
                positional.append(a)
            i += 1
        remote = positional[0] if positional else UNKNOWN_REF
        refspecs = positional[1:] or [UNKNOWN_REF]
        if everything:
            refspecs = [UNKNOWN_REF]
        for spec in refspecs:
            forced = force or spec.startswith("+")
            spec = spec.lstrip("+")
            if spec == UNKNOWN_REF:
                src = dst = UNKNOWN_REF
            elif delete:
                src, dst = "(delete)", _branch_name(spec.split(":", 1)[-1])
            elif ":" in spec:
                left, right = spec.split(":", 1)
                src, dst = (_branch_name(left) if left else "(delete)"), _branch_name(right)
                delete = delete or not left
            else:
                src = dst = _branch_name(spec)
            unnamed = not everything and spec.rpartition(":")[2] in (UNKNOWN_REF, "HEAD", "@", "@{u}", "@{upstream}", "@{push}")
            out.append((folders, Push(remote, src, dst, forced, delete or src == "(delete)", unnamed=unnamed)))
    return out


_DEFAULT_BRANCHES: dict[str, tuple[float, str]] = {}


def default_branch(repo_root: str) -> str | None:
    """The repo's default branch (brindle.git), remembered a minute."""
    if not repo_root:
        return None
    hit = _DEFAULT_BRANCHES.get(repo_root)
    if hit and hit[0] > time.monotonic():
        return hit[1]
    try:
        from brindle import git

        name = git.default_branch(repo_root)
    except Exception:  # noqa: BLE001 - not a repo: no default branch to match
        name = None
    _DEFAULT_BRANCHES[repo_root] = (time.monotonic() + 60, name)
    return name


def push_pattern(match: str) -> tuple[str, str, str] | None:
    """The (source, destination, remote) globs of a push pattern
    ``"<source> → <destination>[ @ <remote>]"``, or None."""
    if PUSH_ARROW not in match:
        return None
    match, _, remote = match.partition(PUSH_AT)
    src, dst = (part.strip() for part in match.split(PUSH_ARROW, 1))
    return (src or "*", dst or "*", remote.strip() or "*")


def _ref_matches(pattern: str, ref: str, repo_root: str, loose: bool) -> bool:
    """``ref`` under a push pattern's glob; an unknown ref matches only ``*``,
    unless ``loose`` (a deny or ask, which errs toward matching)."""
    if pattern == DEFAULT_BRANCH:
        pattern = default_branch(repo_root) or "main"
    if ref == UNKNOWN_REF:
        return loose or pattern == "*"
    return fnmatch.fnmatchcase(ref, pattern)


def push_fits(match: str, push: Push, repo_root: str, loose: bool) -> bool:
    """Whether one push fits push pattern ``match`` (see _ref_matches)."""
    pattern = push_pattern(match)
    if pattern is None:
        return False
    src_pat, dst_pat, remote_pat = pattern
    destination_matches = _ref_matches(dst_pat, push.destination, repo_root, loose)
    if dst_pat == DEFAULT_BRANCH:
        destination_matches |= any(_ref_matches(branch, push.destination, repo_root, loose)
                                   for branch in push.target_defaults)
    return (_ref_matches(src_pat, push.source, repo_root, loose) and destination_matches
            and _ref_matches(remote_pat, push.remote, repo_root, loose))


def push_matches(match: str, req: Request, loose: bool) -> bool:
    """Whether any git push in ``req``'s command fits push pattern ``match``
    (``loose``, a deny or ask: also the git a program may run, _git_invocations)."""
    if not req.command:
        return False
    return any(push_fits(match, push, repo, loose) for push, repo in pushes_in_repos(req, loose))


_PUSH_READS: ContextVar[dict | None] = ContextVar("permission_push_reads", default=None)


@contextmanager
def _push_read_scope():
    """Share local Git reads across rules, never across permission checks."""
    if _PUSH_READS.get() is not None:
        yield
        return
    token = _PUSH_READS.set({})
    try:
        yield
    finally:
        _PUSH_READS.reset(token)


def _push_git(folder: str, *args: str) -> str | None:
    from brindle import git

    cache = _PUSH_READS.get()
    key = (folder, *args)
    if cache is not None and key in cache:
        return cache[key]
    try:
        proc = git.run(list(args), folder, check=False, timeout=TRACKED_GIT_SECONDS)
        value = proc.stdout if proc.returncode == 0 else None
    except (git.GitError, OSError):
        value = None
    if cache is not None:
        cache[key] = value
    return value


def _push_targets(folder: str, pushes: list[Push], config: dict[str, list[str]]) -> list[Push]:
    """Protect every effective destination's HEAD, without contacting a server.

    Git expands pushurl and URL rewrites for us. A remote-tracking HEAD is
    not sufficient proof: its URL may have changed since it was fetched.
    Keep the source repo's existing protection as well as these defaults.
    """
    unknown = [replace(push, destination=UNKNOWN_REF) for push in pushes]
    remote = pushes[0].remote
    for key, values in config.items():
        if key in (f"remote.{remote}.url", f"remote.{remote}.pushurl") or key.startswith("url."):
            # Git's line-oriented URL output cannot distinguish an embedded
            # newline from another URL. Check the lossless config read first.
            if any(re.search(r"[\x00-\x1f\x7f]", value) for value in (key, *values)):
                return unknown
    urls = _push_git(folder, "remote", "get-url", "--push", "--all", remote)
    defaults = []
    for url in (urls or "").removesuffix("\n").split("\n"):
        if re.search(r"[\x00-\x1f\x7f]", url):
            break
        if url.startswith("file://"):
            # Only literal absolute file paths: URL parsers strip controls,
            # and Unicode percent-decoding can replace Git's actual bytes.
            path = url[7:] if url.startswith("file:///") and not any(c in url for c in "%?#") else ""
        else:
            # Git for Windows reads C:/x and C:\x as a local folder, not host:path.
            path = url if ":" not in url or pathkeys.windows() and re.match(r"[A-Za-z]:[\\/]", url) else ""
        if not path or path.startswith("~"):
            break
        target = os.path.join(folder, path)
        head = _push_git(target, "symbolic-ref", "--quiet", "HEAD")
        if not head or not head.startswith("refs/heads/"):
            break
        defaults.append(head.strip().removeprefix("refs/heads/"))
    else:
        if defaults:
            return [replace(push, target_defaults=tuple(defaults)) for push in pushes]
    return unknown


def _resolve_push(req: Request, push: Push, folder: str) -> list[Push]:
    """Resolve omitted refspecs and HEAD using only the invoking worktree.

    Unknown options, config, refspecs or shell locations retain an unknown
    destination, so resolving part of a push can never grant the whole push.
    """
    unknown = [replace(push, destination=UNKNOWN_REF)]
    words = simple_argv(req.command)
    if not words or os.path.basename(words[0]) != "git":
        return [push]
    i = 1
    while i + 1 < len(words) and words[i] == "-C":
        i += 2
    if words[i:i + 1] != ["push"]:
        return unknown
    args = words[i + 1:]
    if push.destination != UNKNOWN_REF:
        return [push]
    positional = []
    for arg in args:
        if arg.startswith("-"):
            if arg not in ("-u", "--set-upstream", "-q", "--quiet", "-v", "--verbose", "-n", "--dry-run",
                           "--porcelain", "--progress", "--atomic", "--no-verify"):
                return unknown
        else:
            positional.append(arg)
    # Only HEAD without a destination is resolved here. Other revision
    # expressions and wildcard refspecs keep their existing conservative match.
    if len(positional) > 1 and positional[1:] != ["HEAD"]:
        return unknown
    branch = _push_git(folder, "symbolic-ref", "--quiet", "HEAD")
    raw = _push_git(folder, "config", "--includes", "--null", "--list")
    if not branch or not branch.startswith("refs/heads/") or raw is None:
        return unknown
    branch = branch.strip().removeprefix("refs/heads/")
    config: dict[str, list[str]] = {}
    for entry in raw.split("\0"):
        if entry:
            key, _, value = entry.partition("\n")
            config.setdefault(key, []).append(value)

    def get(key: str, default: str = "") -> str:
        return config.get(key, [default])[-1]

    upstream_remote = get(f"branch.{branch}.remote")
    remotes = [key[7:-4] for key in config if key.startswith("remote.") and key.endswith(".url")]
    remote = (positional[0] if positional else get(f"branch.{branch}.pushremote") or get("remote.pushdefault")
              or upstream_remote or (remotes[0] if len(remotes) == 1 else "origin"))
    if remote not in remotes or not get(f"remote.{remote}.url"):
        return unknown
    if f"remote.{remote}.mirror" in config and get(f"remote.{remote}.mirror").lower() not in (
            "false", "no", "off", "0"):
        return unknown
    if len(positional) == 2:
        return _push_targets(folder, [replace(push, remote=remote, source=branch, destination=branch)], config)
    specs = config.get(f"remote.{remote}.push")
    if specs is not None:
        resolved = []
        for spec in specs:
            force = spec.startswith("+")
            src, colon, dst = spec.removeprefix("+").partition(":")
            source = branch if src == "HEAD" else _branch_name(src)
            destination = _branch_name(dst) if colon else source
            # A non-branch namespace or a revision is not proof of a branch.
            if source == UNKNOWN_REF or any(
                    ref.startswith(("heads/", "tags/", "remotes/"))
                    or ref.startswith("refs/") and not ref.startswith("refs/heads/") for ref in (src, dst)):
                destination = UNKNOWN_REF
            resolved.append(Push(remote, source, destination, push.force or force, push.delete or not src,
                                 unnamed=push.unnamed))
        return _push_targets(folder, resolved, config)
    mode = get("push.default", "simple")
    if mode == "current" or mode == "simple" and remote != (upstream_remote or "origin"):
        destination = branch
    elif mode in ("simple", "upstream", "tracking"):
        merges = config.get(f"branch.{branch}.merge", [])
        if len(merges) != 1 or not merges[0].startswith("refs/heads/") or remote != upstream_remote:
            return unknown
        destination = _branch_name(merges[0])
        if mode == "simple" and destination != branch:
            return unknown
    else:
        return unknown
    return _push_targets(folder, [replace(push, remote=remote, source=branch, destination=destination)], config)


def pushes_in_repos(req: Request, loose: bool = False) -> list[tuple[Push, str]]:
    """Each push in ``req``'s command with the repo it runs in, where a push
    pattern's default branch is read: its folder's (its Cwd, then git -C), not
    only the session's. The session's when git can't tell. ``loose``: see _git_invocations."""
    from brindle import git

    cache = _PUSH_READS.get()
    key = ("pushes", req, loose)
    if cache is not None and key in cache:
        return cache[key]

    def repo_of(folders: list[str]) -> str:
        folder = os.path.join(req.cwd or req.worktree or "", *map(_shell_expanduser, folders))
        try:
            # normpath: git -C C:/x and C:\x are one repo, whose root is spelled one way (paths.native).
            return git.main_repo_root(os.path.normpath(folder)) if folder else req.repo_root
        except Exception:  # noqa: BLE001 - not a repo, or a folder only the run knows
            return req.repo_root

    out = []
    for folders, push in _pushes_with_folders(req.command or "", loose):
        folder = os.path.join(req.cwd or req.worktree or "", *map(_shell_expanduser, folders))
        repo = repo_of(folders)
        out.extend((resolved, repo) for resolved in _resolve_push(req, push, folder))
    if cache is not None:
        cache[key] = out
    return out


# -- read-only commands ---------------------------------------------------------------------------
#
# A command whose every part only reads (grep, ls, cat, head ...) joined by
# pipes or &&, with quoting the shell may read any way (an escaped regex), is
# safe to run even when it can't be parsed into exact allow rules: the
# preset rule d-readonly allows it (a readonly-pipeline rule, which decide
# reads through ``readonly_pipeline`` with the rules in force). Anything that writes a
# file (a redirection other than to /dev/null), reads one through an input
# redirect, substitutes a command, sets a variable first, runs a program not
# on the list (or one named by a path), recurses into a directory, or reads a
# file a read deny covers goes through the normal decision.

# program -> (short option letters, long options) that make it write a file,
# run another program or read a whole tree; a short letter counts anywhere in
# an option cluster (``sort -ro out``), a long option with or without
# ``=value``. Only programs audited for such options are listed; ``uniq``'s
# second operand is an output file, so it takes one operand at most (see
# _readonly_part). grep, rg and wc take only the options OPTION_CHECKS knows.
READONLY_PROGRAMS: dict[str, tuple[str, tuple[str, ...]]] = {
    "grep": ("", ()), "egrep": ("", ()), "fgrep": ("", ()), "rg": ("", ("--pre", "--pre-glob")),
    "ls": ("", ()), "cat": ("", ()), "head": ("", ()), "tail": ("", ()), "wc": ("", ()), "nl": ("", ()),
    "tac": ("", ()), "rev": ("", ()), "fold": ("", ()), "expand": ("", ()), "unexpand": ("", ()),
    "cut": ("", ()), "tr": ("", ()), "paste": ("", ()), "comm": ("", ()), "column": ("", ()), "seq": ("", ()),
    "sort": ("o", ("--output", "--compress-program", "--files0-from")), "uniq": ("", ()),
    "diff": ("r", ("--recursive",)), "cmp": ("", ()), "file": ("C", ("--compile",)), "stat": ("", ()),
    "du": ("", ()),
    "df": ("", ()), "pwd": ("", ()), "echo": ("", ()), "printf": ("", ()), "which": ("", ()),
    "whereis": ("", ()), "type": ("", ()), "basename": ("", ()), "dirname": ("", ()), "realpath": ("", ()),
    "readlink": ("", ()), "true": ("", ()), "false": ("", ()), "test": ("", ()), "[": ("", ()), "whoami": ("", ()),
    "uname": ("", ()), "printenv": ("", ()), "strings": ("", ()), "od": ("", ()), "hexdump": ("", ()),
    "md5": ("", ()), "md5sum": ("", ()), "shasum": ("", ()), "sha256sum": ("", ()), "jq": ("", ()),
    "yq": ("i", ("--inplace",)), "tree": ("o", ()), "locate": ("", ()),
    "fd": ("xX", ("--exec", "--exec-batch")), "fdfind": ("xX", ("--exec", "--exec-batch")),
}
ONE_OPERAND = frozenset({"uniq"})
# Programs that read names, never a file's contents: no read deny is checked against their arguments.
NAME_ONLY = frozenset({"ls", "tree", "find", "du", "df", "stat", "pwd", "echo", "printf", "which", "whereis",
                       "type", "basename", "dirname", "realpath", "readlink", "true", "false", "test", "[",
                       "whoami", "uname", "seq", "locate", "fd", "fdfind", "hostname"})
# Programs whose arguments are only text they print or compare: a word only the run
# knows ("behind: $(git rev-list ...)", [ "$s" = done ]) leaves them read-only.
TEXT_ONLY = frozenset({"echo", "test", "[", "[[", "true", "false"})

# The options _reads_only_named accepts, written out in full: GNU tools
# also take any unambiguous abbreviation of a long option (--recur is
# --recursive), so an option not listed here is refused, never guessed.
# grep: flags (a cluster may end in one taking a value, attached or next),
# then long flags and long options taking a value.
_GREP_SHORT = re.compile(r"-[nilcwvoxFEGHhsqLZaIUrRz0-9]*(?P<value>[efmABC].*)?", re.DOTALL)
_GREP_FLAGS = ("--line-number", "--ignore-case", "--no-ignore-case", "--count", "--word-regexp", "--line-regexp",
               "--invert-match", "--only-matching", "--fixed-strings", "--extended-regexp", "--basic-regexp",
               "--perl-regexp", "--with-filename", "--no-filename", "--no-messages", "--quiet", "--silent",
               "--files-with-matches", "--files-without-match", "--null", "--null-data", "--text",
               "--byte-offset", "--initial-tab", "--color", "--colour", "--recursive", "--dereference-recursive")
_GREP_VALUES = ("--regexp", "--file", "--max-count", "--after-context", "--before-context", "--context",
                "--label", "--color", "--colour", "--binary-files", "--include", "--exclude", "--exclude-dir")
_GREP_RECURSIVE = re.compile(r"-[^-]*[rR].*|--(recursive|dereference-recursive)")
# The most files a recursive read is checked across (_reads_clear); past it, it isn't clear.
WALK_LIMIT = 5000
_WC = re.compile(r"-[cmlwL]+|--(bytes|chars|lines|words|max-line-length)")
# rg's (it takes no abbreviations, but the same rule holds): flags, and those taking a value.
_RG_FLAGS = re.compile(r"-[nilcwvoxFsSHNu]+|--(line-number|ignore-case|smart-case|case-sensitive|files-with-matches"
                       r"|count|word-regexp|invert-match|only-matching|fixed-strings|no-heading|heading"
                       r"|with-filename|no-filename|hidden|no-ignore|json|vimgrep)")
_RG_VALUES = ("-e", "--regexp", "-m", "--max-count", "-A", "-B", "-C", "--after-context",
              "--before-context", "--context", "-t", "--type", "-T", "--type-not")


def _grep_options_known(args: list[str], filters: dict[int, tuple[str, str]] | None = None) -> bool:
    """Search flags and literal patterns, without a pattern file or an
    unknown option that might consume a path or launch another program."""
    i = 0
    while i < len(args):
        arg = args[i]
        if arg == "--":
            return True
        if arg.startswith("--"):
            name, eq, value = arg.partition("=")
            if name == "--file":
                return False
            if eq and name not in _GREP_VALUES or not eq and name not in (*_GREP_FLAGS, *_GREP_VALUES):
                return False
            if name in ("--include", "--exclude", "--exclude-dir") and filters is not None:
                if not eq and i + 1 >= len(args):
                    return False
                filters[i if eq else i + 1] = (name, value if eq else args[i + 1])
            if not eq and name in _GREP_VALUES and name not in _GREP_FLAGS:
                i += 1  # its value is the next word
        elif arg.startswith("-") and arg != "-":
            short = _GREP_SHORT.fullmatch(arg)
            if short is None:
                return False
            value = short.group("value")
            if value is not None and value.startswith("f"):
                return False
            if value is not None and len(value) == 1:
                i += 1  # its value is the next word
        i += 1
    return True


def _search_filters(words: list[str]) -> dict[int, tuple[str, str]]:
    """Positions and values of grep's filename filters, which name no input
    files. Option parsing matters: after --, or as another option's value,
    a word spelled --include=... is not a filter."""
    filters: dict[int, tuple[str, str]] = {}
    if words[0] in ("grep", "egrep", "fgrep") and _grep_options_known(words[1:], filters):
        return {i + 1: value for i, value in filters.items()}
    return {}


def _grep_selected(name: str, filters: tuple[tuple[str, str], ...], *,
                   path: str = "", directory: bool = False) -> bool:
    """Whether grep can search this file. File filters are ordered:
    the last matching include/exclude wins; directory exclusions prune walks.
    Check both basename-only and BSD basename-or-path matching. Keep the
    operand's spelling (including ./), plus its normalized spelling, since
    traversal implementations can normalize directory components differently.
    Escapes and locale bracket classes cannot safely prove exclusion."""
    if any(any(c in p for c in ("\\", "[:", "[=", "[.")) for _, p in filters):
        return True
    filters = tuple((kind, p.replace("[^", "[!")) for kind, p in filters)
    if directory:
        # Directory patterns must exclude the basename on every supported grep.
        # In particular, BSD grep does not treat "nested/" as "nested". Paths
        # need implementation-specific matching, so they cannot justify pruning.
        return not any(kind == "--exclude-dir" and "/" not in p and fnmatch.fnmatchcase(name, p)
                       for kind, p in filters)
    files = [(kind, p) for kind, p in filters if kind != "--exclude-dir"]
    # Git Bash's grep spells the paths it walks with forward slashes, as the patterns are.
    for candidate in dict.fromkeys(pathkeys.slashed(c) for c in (name, path, os.path.normpath(path))):
        selected = not files or files[0][0] != "--include"
        for kind, pattern in files:
            if fnmatch.fnmatchcase(name, pattern) or fnmatch.fnmatchcase(candidate, pattern):
                selected = kind == "--include"
        if selected:
            return True
    return False


def _reads_only_named(program: str, args: list[str], cwd: str) -> bool:
    """Whether ``program`` with ``args`` reads only files its arguments
    name, or the trees of the directories they name when it recurses (which
    _reads_clear then walks): no list of names read from a file, no command
    run (rg's --pre). grep and wc take only the options listed above (so no
    --files0-from or --devices, however spelled); rg only the options it
    knows (anything else could take the operand that would have been a path)."""
    if program in ("grep", "egrep", "fgrep"):
        return _grep_options_known(args)
    if program == "wc":
        return all(_WC.fullmatch(a) or a == "-" or not a.startswith("-") for a in args)
    if program != "rg":
        return True
    i = 0
    while i < len(args):
        arg = args[i]
        if arg == "--":
            break
        if arg in _RG_VALUES:
            i += 2
            continue
        if not _RG_FLAGS.fullmatch(arg) and arg.startswith("-") and arg != "-":
            return False
        i += 1
    return True


def _recurses(words: list[str]) -> bool:
    """Whether the read-only command ``words`` reads whole directory trees."""
    if words[0] == "rg":
        return True
    return words[0] in ("grep", "egrep", "fgrep") and any(_GREP_RECURSIVE.fullmatch(a) for a in words[1:]
                                                          if a.startswith("-"))


def _follows_links(words: list[str]) -> bool:
    """Whether a recursive grep may follow every symbolic link it meets (GNU's -R)."""
    return words[0] in ("grep", "egrep", "fgrep") and any(
        a == "--dereference-recursive" or re.fullmatch(r"-[^-]*R.*", a) for a in words[1:])


def _search_paths(words: list[str]) -> list[str]:
    """The paths a grep or rg command ``words`` searches: its operands after
    the pattern (none when the pattern came from -e or -f). Only what surely
    takes its value as the next word skips it: --color's is only ever attached
    (--color=always), and BSD grep's --context needs none, so a word after
    either may be the pattern and the operands stay operands."""
    values = (_RG_VALUES if words[0] == "rg"
              else ("-e", "-f", "-m", "-A", "-B", "-C", "-d", "-D",
                    *(v for v in _GREP_VALUES if v not in (*_GREP_FLAGS, "--context"))))
    positional, patterned, i = [], False, 1
    while i < len(words):
        arg = words[i]
        if arg == "--":
            positional += words[i + 1:]
            break
        if arg in values:
            patterned = patterned or arg in ("-e", "-f", "--regexp", "--file")
            i += 2
            continue
        if arg.startswith("-") and arg != "-":
            patterned = patterned or arg.startswith(("--regexp=", "--file=")) or bool(
                re.fullmatch(r"-[^-]*[ef].+", arg))
        else:
            positional.append(arg)
        i += 1
    return positional if patterned else positional[1:]


def _tree(root: str, budget: list[int], filters: tuple[tuple[str, str], ...] = (), *,
          spelling: str, follow: bool = False) -> list[str] | None:
    """Reachable files and directories under ``root`` (.git aside), or None
    past ``budget``. Prune grep's exclusions before spending the shared budget.
    ``follow``: through symlinked directories too (a loop just spends the budget)."""
    out = []
    for top, dirs, files in os.walk(root, followlinks=follow):
        relative = os.path.relpath(top, root)
        searched = spelling if relative == "." else os.path.join(spelling, relative)
        dirs[:] = [d for d in dirs if d != ".git" and _grep_selected(d, filters, directory=True)]
        for name in (*dirs, *(f for f in files if _grep_selected(f, filters, path=os.path.join(searched, f)))):
            budget[0] -= 1
            if budget[0] < 0:
                return None
            out.append(os.path.join(top, name))
    return out


def _has_option(args: list[str], short: str, long: tuple[str, ...]) -> bool:
    """Whether any of ``args`` carries one of the short letters (in any
    cluster, ``-ro``) or long options (``--output`` or ``--output=x``). GNU
    getopt takes any unambiguous prefix of a long option (``--out``,
    ``--compress-prog``), so a prefix of a listed one counts too."""
    for a in args:
        if a.startswith("--"):
            name = a.split("=", 1)[0]
            if len(name) > 2 and any(opt.startswith(name) for opt in long):
                return True
        elif a.startswith("-") and len(a) > 1 and any(c in short for c in a[1:]):
            return True
    return False
FIND_WRITING = ("-exec", "-execdir", "-ok", "-okdir", "-delete", "-fprint", "-fprintf", "-fls", "-fprint0")
# A sed script that only prints: an optional address (line numbers, $, /re/)
# then p, P, l or =. Anything else (s///w, w, r, e ...) may write or run.
SED_PRINT = re.compile(r"^(\d+|\$|/[^/]*/|\d+,(\d+|\$)|/[^/]*/,/[^/]*/)?\s*[pPl=]$")
SED_SCRIPT_OPTIONS = ("-e", "--expression")


def _sed_readonly(args: list[str]) -> bool:
    """Inline scripts that only transform their input; no file writes,
    command execution, in-place edits or scripts loaded from a file."""
    from brindle.permission_groups import _sed_edits_only

    scripts, operands, i = [], [], 0
    while i < len(args):
        a = args[i]
        if a in SED_SCRIPT_OPTIONS:
            if i + 1 >= len(args):
                return False
            scripts.append(args[i + 1])
            i += 2
            continue
        if a.startswith("--expression="):
            scripts.append(a.split("=", 1)[1])
        elif a.startswith("-e") and a != "-e":
            scripts.append(a[2:])
        elif a.startswith(("-i", "--in-place", "-f", "--file", "-s")):
            return False
        elif a.startswith("-") and a != "-":
            if not re.fullmatch(r"-n|--quiet|--silent|-E|-r|--regexp-extended|--posix|-z|--null-data|-u|--unbuffered|--debug", a):
                return False
        else:
            operands.append(a)
        i += 1
    if not scripts:
        if not operands:
            return False
        scripts, operands = operands[:1], operands[1:]
    return all(SED_PRINT.fullmatch(s.strip()) or _sed_edits_only(s) for s in scripts)


def _awk_readonly(args: list[str]) -> bool:
    """An inline awk filter with no execution, redirects or indirect input.

    Only -F and -v options are understood; -f, implementation-specific
    options and extension directives can load code we have not checked.
    getline and ARGV/ARGC can read files absent from the command's operands.
    Reject them even when their names occur in a string or comment.
    """
    i = 0
    while i < len(args):
        arg = args[i]
        if arg == "--":
            i += 1
            break
        if arg in ("-F", "-v"):
            if i + 1 >= len(args):
                return False
            i += 2
        elif arg.startswith(("-F", "-v")):
            i += 1
        elif arg.startswith("-"):
            return False
        else:
            break
    if i >= len(args):
        return False
    # awk joins continued source lines before recognizing identifiers.
    script = args[i].replace("\\\n", "")
    return not (any(c in script for c in "|>@")
                or re.search(r"\b(system|getline|ARGV|ARGC|ENVIRON|PROCINFO)\b", script))


def _head_tail_names_no_file(args: list[str]) -> bool:
    """Every word a head's or tail's option, a number only as the value of -n or -c: a
    bare 5 is a file's name. (tail +5 is an offset to one tail, a file to another.)"""
    at = 0
    while at < len(args):
        arg = args[at]
        at += 1
        if arg in ("-n", "-c"):
            if at >= len(args) or not re.fullmatch(r"[+-]?\d+", args[at]):
                return False
            at += 1
        elif not re.fullmatch(r"-\d+|-[nc]\+?\d+|-[qv]", arg):
            return False
    return True


def _reads_only_stdin(words: list[str]) -> bool:
    """Whether a reader with these literal words (the caller knows no word is
    one only the run knows, nor a pattern the shell expands: "$x" may be
    --file=...) names no file at all (grep -v x, head -5, wc -l), so it reads
    only its pipe wherever it runs. Every option is one this knows takes no file."""
    program, args = words[0], words[1:]
    if program == "cat":
        return not args
    if program in ("head", "tail"):
        return _head_tail_names_no_file(args)
    if program == "wc":
        return all(_WC.fullmatch(arg) for arg in args)
    if program == "grep":
        if _recurses(words) or _search_paths(words):
            return False
        for arg in args:
            if arg.startswith("--"):
                name = arg.partition("=")[0]
                if name == "--file" or name not in (*_GREP_FLAGS, *_GREP_VALUES):
                    return False
            elif arg.startswith("-") and (not _GREP_SHORT.fullmatch(arg) or "f" in arg[1:]):
                return False
        return True
    if program == "sed":
        return (_sed_readonly(args) and not any(a.startswith(("-e", "--expression")) for a in args)
                and sum(1 for a in args if not a.startswith("-")) == 1)
    if program == "awk":
        return _awk_readonly(args) and sum(1 for a in args if not a.startswith("-")) == 1
    return False


def _readonly_part(req: Request, words: list[str]) -> bool:
    """Whether the simple command ``words`` only reads (see the section above).
    A program named by a path (``./cat``) could be anything."""
    if not words or "/" in words[0]:
        return False
    program = words[0]
    args = words[1:]
    if program == "git":
        while args[:1] == ["--no-pager"]:
            args = args[1:]
        return _readonly_git(req, ["git", *args]) or _git_search(req, words) is not None
    if not _reads_only_named(program, args, req.cwd or req.worktree):
        return False
    if program == "find":
        return not any(a in FIND_WRITING for a in args)
    if program == "sed":
        return _sed_readonly(args)
    if program == "awk":
        return _awk_readonly(args)
    if program == "tee":
        return not any(not a.startswith("-") for a in args)   # tee with no file only echoes
    if program == "hostname":
        return not any(not a.startswith("-") for a in args)   # with an operand it sets the name
    audited = READONLY_PROGRAMS.get(program)
    if audited is None:
        return False
    if _has_option(args, *audited):
        return False
    if program in ONE_OPERAND and sum(1 for a in args if not a.startswith("-")) > 1:
        return False
    return True


def _expanded(req: Request, word: str) -> list[str] | None:
    """The names ``word`` may stand for as the shell expands it in ``req.cwd``:
    itself (a leading ``~`` expanded), and each file a pathname pattern in it
    matches, dotfiles included. None when listing them would take more than
    _GLOB_BUDGET directory entries."""
    names = [os.path.expanduser(word)]
    if any(c in word for c in "*?["):
        found = _bounded_glob(os.path.expanduser(word), req.cwd or req.worktree or None)
        if found is None:
            return None
        names += found
    return names


# The most directory entries expanding one pattern may look at: past it, brindle can't know its names.
_GLOB_BUDGET = 5000


def _bounded_glob(pattern: str, root: str | None) -> list[str] | None:
    """The names ``pattern`` matches from ``root``, dotfiles included (as
    glob.glob names them, ``[^`` read as ``[!``), or None once that would
    look at more than _GLOB_BUDGET directory entries."""
    budget = _GLOB_BUDGET
    # A drive (C:) or UNC share starts the walk on Windows; joining the pieces to "/" would lose it.
    drive, rest = os.path.splitdrive(pattern)
    found = [drive + ("/" if rest[:1] in ("/", os.sep) else "")]
    pieces = [p for p in re.split(r"[\\/]" if pathkeys.windows() else "/", rest.replace("[^", "[!")) if p]
    for n, piece in enumerate(pieces):
        last, matched = n == len(pieces) - 1, []
        for path in found:
            if not glob.has_magic(piece):
                budget -= 1
                if os.path.lexists(os.path.join(root or "", path, piece)):
                    matched.append(posixpath.join(path, piece))
                continue
            try:
                entries = os.scandir(os.path.join(root or "", path) or ".")
            except OSError:
                continue
            with entries:
                for entry in entries:
                    budget -= 1
                    if budget < 0:
                        return None
                    if fnmatch.fnmatchcase(entry.name, piece) and (last or entry.is_dir()):
                        # As bash names a match: with /, so a rule about tests/x.py meets it on Windows too.
                        matched.append(posixpath.join(path, entry.name))
        if budget < 0:
            return None
        found = matched
    return sorted(found) if pieces else []


def _reads_clear(req: Request, words: list[str], path_denies: list[Rule]) -> bool:
    """Whether no read deny in ``path_denies`` covers a file ``words`` may
    read: every argument except grep's filename filters counts as a possible
    read, an option's attached
    value too (``-fFILE``, ``--file=FILE``), each pattern expanded, and for
    a recursive grep or rg everything under each directory it names (the
    working directory when it names none). A pattern the expansion here
    can't read exactly (``[[:alpha:]]``), or a tree past WALK_LIMIT, is never clear."""
    if words[0] in NAME_ONLY or not path_denies:
        return True
    search = _git_search(req, words)
    if search is not None:
        req, words = search
    cwd = req.cwd or req.worktree
    names: list[str] = []
    filters = _search_filters(words)
    for i, word in enumerate(words[1:], 1):
        if i in filters or word in ("--include", "--exclude", "--exclude-dir") and i + 1 in filters:
            continue
        if any(c in word for c in "*?[") and ("[:" in word or "[=" in word or "[." in word):
            return False
        expanded = _expanded(req, word)
        if expanded is None:
            return False
        for name in expanded:
            names.append(name)
            if name.startswith("--"):
                names.append(name.partition("=")[2])
            elif name.startswith("-"):
                names += [name[i:] for i in range(2, len(name))]
    if _recurses(words):
        expanded = [_expanded(req, word) for word in _search_paths(words)]
        if None in expanded:
            return False
        paths = [name for names in expanded for name in names]
        dirs = ([n for n in paths if n and os.path.isdir(os.path.join(cwd, n))] if paths else ["."])
        # GNU's --context takes the next word (BSD's doesn't): its operands may be fewer, even none, so here too.
        if words[0] != "rg" and "--context" in words and "." not in dirs:
            dirs.append(".")
        budget = [WALK_LIMIT]
        for d in dirs:
            found = _tree(os.path.join(cwd, d), budget, tuple(filters.values()), spelling=d,
                          follow=_follows_links(words))
            if found is None:
                return False
            names += found
    reads = [replace(req, kind="read", command=None, path=os.path.join(cwd, name)) for name in names if name]
    return not any(rule_matches(rule, read) for rule in path_denies for read in reads)


def readonly_pipeline(req: Request, rules: list[Rule], checks: list[str] | None = None) -> bool:
    """Whether ``req`` is one of the read-only commands this section describes: one or more joined by control operators,
    with no live substitution, input or file redirection, heredoc or subshell
    (what _simple_commands reads). Literal substitution spellings also pass
    the shell reader, which checks builtins that evaluate their arguments.
    Each part must be a listed program used in a way that
    writes nothing and reads no file a read deny in ``rules`` covers; and no
    bash deny or ask in ``rules`` applies to the whole command or any part
    of it. Quoting is read as the shell reads it, so an escaped regex
    (``grep -v "^ \\|^$"``) is no reason to ask."""
    from brindle.native.permissions import _joined, _simple_commands, _tokens

    command = req.command
    if req.kind != "bash" or not command:
        return False
    if "$(" in command or "`" in command:
        # Quoted or escaped spellings remain arguments, not substitutions.
        # Still use the shell reader: builtins such as printf -v can evaluate
        # even quoted array subscripts. Its refusal must not become an allow.
        if _substitution_spans(command) != [] or shell_parts(req) is None:
            return False
    tokens = _tokens(command)
    if tokens is None or any(is_op and "<" in text for is_op, text in tokens):
        return False
    if _tokens(command, word_pattern=_NO_TILDE) is None:
        return False    # an unquoted ~ the shell expands (~/x, a=~/x), reaching outside the worktree
    parsed = _simple_commands(command)
    if not parsed or any(after not in (*COMPOUND_SEPARATORS, "||") for _, after in parsed):
        return False
    if not all(_readonly_part(req, words) for words, _ in parsed):
        return False
    restrictions = [r for r in rules if r.kind == "bash" and r.decision in ("deny", "ask")]
    for rule in restrictions:
        join = shlex.join if rule.match_type in _WORD_MATCHERS else _joined
        parts = [req, *(replace(req, command=join(words)) for words, _ in parsed)]
        if any(rule_matches(rule, part, checks) for part in parts):
            return False
    path_denies = [r for r in rules if r.kind == "read" and r.decision == "deny"]
    if (restrictions or path_denies) and _restriction_parts(command) is None:
        # Unquoted pathname patterns: a restriction may match what they expand to.
        assigned: list[bool] = []
        redirects: list[tuple[str, str]] = []
        patterns = _restriction_parts(command, word_pattern=RESTRICTION_WORD, assigned=assigned, redirects=redirects)
        if patterns is not None and not _globs_excluded(req, patterns, restrictions, path_denies, assigned, redirects):
            return False
    return all(_reads_clear(req, words, path_denies) for words, _ in parsed)


# -- destructive commands --------------------------------------------------------------------------

# What a recursive rm must not be pointed at: the root, a top-level folder, or the home directory.
DESTRUCTIVE_TARGETS = re.compile(r"^(/|/\*|/[^/]+/?|~|~/|~/\*|\$HOME|\$\{HOME\}|\$HOME/|\$HOME/\*|\.\.?/?)$")


def destructive_rm(command: str) -> bool:
    """Whether ``command`` runs ``rm`` recursively (``-r``/``-R``/``--recursive``,
    in any flag cluster or spelling) at the root, a top-level folder, the home
    directory or the working directory itself, or with ``--no-preserve-root``,
    itself or through a program that runs what it's given (sudo rm, xargs rm)."""
    for run in _program_invocations(command, "rm", loose=True, conservative=True):
        flags, targets, options = [], [], True
        for word in run[1:]:
            if options and word == "--":
                options = False
            elif options and word.startswith("-"):
                flags.append(word)
            else:
                targets.append(word)
        # GNU rm accepts unambiguous long-option prefixes.
        if any(f.startswith("--no") and "--no-preserve-root".startswith(f) for f in flags):
            return True
        recursive = any(f.startswith("--r") and "--recursive".startswith(f)
                        or not f.startswith("--") and any(c in f for c in "rR") for f in flags)
        homes = {_slashed(h).rstrip("/") for h in (*_homes(every=True), _shell_home())}
        if recursive and any(DESTRUCTIVE_TARGETS.fullmatch(t) or _slashed(t).rstrip("/") in homes
                             or pidctl.WINDOWS and _DRIVE_ROOT.fullmatch(t) for t in targets):
            return True
    return False


def _plain_rm(words: list[str]) -> bool:
    """An rm that can't be ``destructive_rm``'s whatever its patterns match:
    none of its flags recurses, and no word can become one. A pattern's first
    character is literal and no dash, so what it expands to is never a flag; a
    word only the run knows could be anything. Long options are refused, not
    read (GNU rm takes abbreviations: --rec)."""
    if not words or os.path.basename(words[0]) != "rm":
        return False
    for word in words[1:]:
        if word.startswith("-"):
            if not re.fullmatch(r"-[A-Za-z]+", word) or re.search("[rR]", word):
                return False
        elif not word or word[0] in "*?[" or re.search(r"`|\$|\{[^}\s]*,", word):
            return False
    return True


def forced_push(command: str, loose: bool = False) -> bool:
    """A push that forces (a flag, or a ``+refspec``) or deletes a branch."""
    return any(p.force or p.delete for p in push_calls(command, loose))


# git commands a force flag can't make discard work: those that only read,
# add -f (adds an ignored file), config -f (names the file), rebase -f
# (rebases anyway) and gc --force. Any other forced command may (switch -f,
# rm -f, mv -f, tag -f ...), so the list names the safe ones.
_GIT_UNFORCED = frozenset({*READONLY_GIT, "rev-parse", "merge-base", "rev-list", "ls-files", "ls-tree", "cat-file",
                           "describe", "shortlog", "blame", "grep", "for-each-ref", "name-rev", "show-ref", "add",
                           "config", "rebase", "gc", "cherry"})
# The git commands whose -m/-F (--message/--file) take a message or its file: their value is never an option.
_GIT_MESSAGES = frozenset({"commit", "tag", "merge", "notes", "stash"})


def _git_message_args(sub: str, args: list[str]) -> Iterator[tuple[str, str | None]]:
    """Split options from their values. The first valued letter ends a short
    cluster and consumes its suffix or, if empty, the next word."""
    valued = {"commit": "mFtcCU", "merge": "mFsX"}.get(sub, "mF")
    # Optional commit values are attached only. A bare -S or -u leaves the
    # next option alone, but a letter in its suffix cannot start a message.
    attached = "Su" if sub == "commit" else ""
    remaining = iter(args)
    for arg in remaining:
        if arg == "--":
            yield arg, None
            for path in remaining:
                yield path, None
            return
        option, equals, value = arg.partition("=")
        if option in ("--message", "--file") or (sub == "commit" and option == "--template"):
            yield option, value if equals else next(remaining, None)
        elif re.match(r"-[A-Za-z]", arg):
            at = next((i for i, c in enumerate(arg[1:], 1) if c in valued + attached), None)
            if at is None:
                yield arg, None
            else:
                suffix = arg[at + 1:]
                yield arg[:at + 1], suffix if suffix or arg[at] in attached else next(remaining, None)
        else:
            yield arg, None


def _git_options(sub: str, args: list[str]) -> list[str]:
    """``args`` without the values of a message option (``-m "drop -f"``)."""
    if sub not in _GIT_MESSAGES:
        return args
    out = []
    for option, _ in _git_message_args(sub, args):
        if option == "--":
            break
        out.append(option)
    return out


def destructive_git(command: str, loose: bool = False) -> bool:
    """A git command that discards work: a push that forces or deletes, branch
    -D, reset --hard, switch --discard-changes, or a force flag on any command
    but those in _GIT_UNFORCED and a worktree command other than remove.
    ``loose``: see _git_invocations."""
    for sub, args in _git_calls(command, loose):
        if sub == "reset" and "--hard" in args:
            return True
        if sub == "branch" and any(re.fullmatch(r"-[A-Za-z]*D[A-Za-z]*", a) for a in args):
            return True
        if sub == "switch" and "--discard-changes" in args:
            return True
        if sub in _GIT_UNFORCED or sub == "worktree" and (not args or args[0] != "remove"):
            continue
        if any(_is_force(a) for a in _git_options(sub, args)):
            return True
    return forced_push(command, loose)


def _in_worktree(req: Request) -> bool:
    """A path (resolved) inside a checkout of the session (session_roots), not under .git."""
    if not req.path:
        return False
    real = _realpath(req.path)
    for root in session_roots(req):
        rel = _inside(real, root)
        if rel and ".git" not in Path(rel).parts:
            return True
    return False


def _builtin_matches(rule: Rule, req: Request, checks: list[str]) -> bool:
    if rule.match_type == "tracked":
        return req.kind == "read" and is_tracked(req.path, session_roots(req))
    if rule.match_type == "worktree":
        return req.kind in PATH_KINDS and _in_worktree(req)
    if rule.match_type == "outside-own-worktree":
        return req.kind == "read" and not _own_worktree(req)
    command = (req.command or "").strip()
    if not command:
        return False
    if rule.match_type == "check":
        return simple_argv(command) is not None and command in [c.strip() for c in checks]
    if rule.match_type == "git-readonly":
        argv = simple_argv(command)
        return bool(argv and _readonly_git(req, argv))
    # A deny or ask also sees the git a program may run (uv run git push): _git_invocations.
    loose = rule.decision != "allow"
    if rule.match_type == "git-push":
        return any(sub == "push" for sub, _ in _git_calls(command, loose))
    if rule.match_type == "push":
        if rule.decision != "allow":
            return push_matches(rule.match, req, loose=True)
        # As for any allow: one simple command, all of it covered. A compound is read part by part.
        pushes = pushes_in_repos(req) if simple_argv(command) is not None else []
        return bool(pushes) and all(push_fits(rule.match, push, repo, loose=False) for push, repo in pushes)
    if rule.match_type == "git-force":
        return destructive_git(command, loose) or any(p.force or p.delete for p, _ in pushes_in_repos(req, loose))
    if rule.match_type == "rm-destructive":
        return destructive_rm(command)
    if rule.match_type == "readonly-pipeline":
        return readonly_pipeline(req, [], checks)   # the programs alone: decide adds the rules in force
    return False


def _in_scope(rule: Rule, req: Request, checks: list[str] | None) -> bool:
    """Whether ``rule`` applies to ``req`` at all: its kind, unexpired, in its
    repo (if it names one) and not one of its exclusions."""
    if rule.kind != req.kind or rule.expired():
        return False
    if rule.repo_root and (not req.repo_root or os.path.realpath(req.repo_root) != rule.repo_root):
        return False
    return not any(rule_matches(x, req, checks) for x in rule.exclusions)


def rule_matches(rule: Rule, req: Request, checks: list[str] | None = None) -> bool:
    if not _in_scope(rule, req, checks):
        return False
    if rule.source == "preset" and rule.id == f"d-store-unsupported-{req.kind}":
        return True    # Store.blocking_rules: also a request with no target (a search tool without a URL)
    if rule.match_type in BUILTIN_MATCHERS:
        return _builtin_matches(rule, req, checks or [])
    if req.kind == "bash" and rule.decision == "allow" and simple_argv(req.command) is None:
        return False  # never auto-allow a compound or quoted command
    if req.kind in PATH_KINDS:
        # Each spelling of one file meets the rule alike (paths.match_key); a deny or ask
        # spelled with ~ holds under every home the worker may mean by it (_homes).
        homes = _homes() if rule.decision == "allow" else _homes(every=True)
        glob = rule.match_type == "glob"    # its drive may be a wildcard (?:\x, [cd]:\x)
        values = {pathkeys.match_key(_expand_home(rule.match, h), pattern=glob) for h in homes}
        forms = [pathkeys.match_key(c) for c in path_candidates(req, resolved_only=rule.decision == "allow")]
        if pathkeys.windows():
            # A rule spelled /c/x (Git Bash) is C:\x. One spelled /x, with no drive, names
            # \x on whichever drive is current: a deny or ask holds on every drive.
            values |= {pathkeys.match_key(d, pattern=glob) for v in values if (d := pathkeys.drive_form(v))}
            if rule.decision != "allow" and any(re.match(r"/(?!/)", v) for v in values):
                forms += [c[2:] for c in forms if re.match(r"[a-z]:/", c)]
    else:
        values, forms = {rule.match}, candidates(req)
    for c in forms:
        for value in values:
            if rule.match_type == "exact" and c == value:
                return True
            if rule.match_type == "prefix" and c.startswith(value):
                return True
            if rule.match_type == "glob" and fnmatch.fnmatchcase(c, value):
                return True
    return False


def _homes(every: bool = False) -> list[str]:
    """The home ``~`` stands for: Python's (``os.path.expanduser``). With
    ``every``, on Windows also ``$HOME`` where it is set elsewhere: Python
    reads %USERPROFILE% there, but Git Bash, and a CLI started from it, take
    ``$HOME``; a deny must hold under either."""
    home = os.path.expanduser("~")
    other = os.environ.get("HOME") if every and pathkeys.windows() else None
    if other and pathkeys.match_key(other) != pathkeys.match_key(home):
        return [home, other]
    return [home]


def _shell_home() -> str:
    """What a worker's shell reads ``~`` and ``$HOME`` as. On Windows that is
    Git Bash's ``$HOME`` (Python's home where it isn't set), with forward
    slashes: a backslash in a shell word is an escape, and the value is put
    into words the checks read as the shell does."""
    if not pathkeys.windows():
        return os.path.expanduser("~")
    return (os.environ.get("HOME") or os.path.expanduser("~")).replace("\\", "/")


def _shell_expanduser(word: str) -> str:
    """A shell word's leading ``~`` as the shell reads it (_shell_home)."""
    return _expand_home(word, _shell_home())


def _expand_home(path: str, home: str) -> str:
    """``path`` with a leading ``~`` (alone or before a slash) as ``home``;
    ``~user`` as ``os.path.expanduser`` reads it."""
    if home != os.path.expanduser("~") and (path == "~" or path.startswith(("~/", "~\\"))):
        return home.rstrip("\\/") + path[1:]
    return os.path.expanduser(path)


# -- the engine -------------------------------------------------------------------------------


def all_rules(repo_root: str | None = None) -> list[Rule]:
    """Every rule in force: the org's denies (a Team org's policy,
    brindle.permission_grants.org_denies), the repo's, then the store's (the
    preset's, the person's and learned ones, and the denies standing in for
    rows it can't read)."""
    from brindle import permission_grants

    store = load_store()
    return [*permission_grants.org_denies(repo_root), *(repo_rules(repo_root) if repo_root else []),
            *store.rules, *store.blocking_rules]


def profile_rules(profile) -> list[Rule]:
    """Validated, profile-local deny rules. Profiles can narrow policy only."""
    out = []
    for spec in getattr(profile, "permission_denies", []):
        parts = spec.split(None, 2)
        if len(parts) != 3:
            continue
        kind, match_type, match = parts
        if kind in KINDS and match_type in MATCH_TYPES and match:
            out.append(Rule(kind, match, match_type, "deny", "profile"))
    return out


PROFILE_BASH = re.compile(r"Bash\(([^()*]+?)(:\*)?\)")


def profile_bash_allows(profile) -> list[Rule]:
    """The profile's ``allowed_tools`` shell entries as allow rules, for a
    Codex worker or agy worker under agy_approvals "brindle", which Claude Code's
    ``--allowedTools`` never reaches: ``Bash(git status)`` is that exact
    command, ``Bash(uv run:*)`` it alone or followed by arguments. Like
    every bash allow, a compound or quoted command never matches."""
    return [rule for entry in getattr(profile, "allowed_tools", None) or [] for rule in _profile_bash(entry)]


def _profile_bash(entry: str) -> list[Rule]:
    m = PROFILE_BASH.fullmatch(entry.strip())
    if not m:
        return []
    command = m.group(1).strip()
    out = [Rule("bash", command, "exact", "allow", "profile")]
    if m.group(2):
        out.append(Rule("bash", command + " ", "prefix", "allow", "profile"))
    return out


def invalid_profile_rules(profile) -> list[str]:
    """Profile deny specs ignored by the policy because they are malformed."""
    invalid = list(getattr(profile, "permission_denies_errors", []))
    for spec in getattr(profile, "permission_denies", []):
        parts = spec.split(None, 2)
        if len(parts) != 3 or parts[0] not in KINDS or parts[1] not in MATCH_TYPES or not parts[2]:
            invalid.append(spec)
    return invalid


VERBS = {"deny": "denied", "ask": "asked for", "allow": "allowed"}


def _rule_decision(req: Request, rules: list[Rule], checks: list[str] | None) -> Decision | None:
    """The first rule that has a say, by precedence: deny > ask > allow."""
    for wanted in ("deny", "ask", "allow"):
        for rule in rules:
            if rule.decision != wanted:
                continue
            # A read-only pipeline is one only while no rule in force restricts what it runs or reads.
            if (_in_scope(rule, req, checks) and readonly_pipeline(req, rules, checks)
                    if rule.match_type == "readonly-pipeline" else rule_matches(rule, req, checks)):
                return Decision(wanted, f"{VERBS[wanted]} by {rule.source} rule {rule.id} ({rule.describe()})", rule)
    return None


# A secret's name has a _-separated part that is, or ends in, one of these
# words (GH_TOKEN, OPENAI_APIKEY, NPM_AUTHTOKEN), or is PAT or PASS, or a PWD
# after another part (MYSQL_PWD, not PWD), each maybe numbered (GH_TOKEN2); a
# word that only starts a part (TOKENIZERS, AUTHOR) doesn't count.
_SECRET_NAME = re.compile(r"(?:(?:^|_)(?:[A-Z0-9]*(?:TOKEN|SECRET|KEY|PASSWORD|PASSWD|AUTH|CREDENTIAL|PRIVATE)S?"
                          r"|PATS?|PASS)|_PWD)\d*(?=_|$)", re.I)
_NOT_SECRET = frozenset({"SSH_AUTH_SOCK"})    # a socket path


def _secret_name(name: str) -> bool:
    return name.upper() not in _NOT_SECRET and bool(_SECRET_NAME.search(name))


_HOME_REFERENCE = re.compile(r"\$\{HOME\}|\$HOME(?![A-Za-z0-9_])")
# Key and token stores under a home: a command touching one (reading, copying,
# archiving, uploading it) can leak credentials, whatever program does it; the
# set Codex's sandbox denies (providers.CODEX_DENIED_READS) plus brindle's
# own secrets (_brindle_secret_paths).
_CREDENTIAL_DIRS = (".ssh", ".gnupg", ".aws", ".config")
_CREDENTIAL_FILES = (".netrc", ".npmrc", ".git-credentials", ".docker/config.json")
# Another account's home, whose stores are as secret as this one's (in any case: Windows
# paths are compared by paths.match_key, which folds it).
_OTHER_HOME = re.compile(r"^(?:/Users/[^/]+|/home/[^/]+|/var/root|/root)(?=/|$)", re.IGNORECASE)
# A word that is a path under a home once its quotes are gone: ~user and path components.
_TILDE_PATH = re.compile(r"~[A-Za-z0-9_.-]*(?:/[A-Za-z0-9_.\-*?\[\]+@%,]+)*/?")
# Existence tests reveal no contents; listings and metadata expose the stores
# denied to providers' file tools by credential_paths(), on every preset.
_HARMLESS_CHECKS = frozenset({"test", "[", "[["})
# An option that makes a command print a secret it would otherwise keep
# (gh auth status --show-token, aws ssm get-parameter --with-decryption).
_SECRET_FLAG = re.compile(r"^--?(?:show|reveal|print|include|dump|export)-?"
                          r"(?:tokens?|secrets?|passwords?|passwd|keys?|credentials?)(?:[-=]|$)"
                          r"|^--with-decryption$", re.I)


_GITHUB_HELPER = "_github-credential"                  # github_connect's helper, as `brindle` is asked for it
_GITHUB_HELPER_ROUTE = "/v1/github/credential"         # github_connect.CREDENTIAL_PATH
_GITHUB_REQUEST_ROUTE = "/v1/github/request"           # github_connect.REQUEST_PATH, and WRITE_PATH under it


def _brindle_secret_paths() -> list[str]:
    """brindle's own secrets on disk: the daemon's token, its key store, Pro's
    credentials, the Codex sign-in it keeps (the Codex sandbox's denies,
    providers._codex_denied_reads) and, while Team chat is in use, its storage."""
    from brindle import chat_storage, github_connect, keystore, provider_homes
    from brindle.daemon import lifecycle
    from brindle.pro import credentials

    paths = [lifecycle.info_path(), brindle_home() / keystore.KEYS_SERVICE, credentials.file_store_dir(),
             *github_connect.store_paths(), provider_homes.source("codex") / "auth.json"]
    if (own := provider_homes.home("codex")) is not None:
        paths.append(own / "auth.json")
    chat = chat_storage.denied_paths() if chat_storage.in_use() else ()
    return [os.path.normpath(str(p)) for p in paths] + list(chat)


def credential_paths() -> list[str]:
    """Every credential store a worker may not touch, for a CLI's own file
    rules (a Claude worker's Read/Edit denies): ``~/``-spelled stores and
    brindle's own secrets' absolute paths. Team chat storage is listed whether
    or not chat is in use: these rules are fixed when the agent starts."""
    from brindle import chat_storage

    stores = ["~/.ssh", "~/.gnupg", "~/.aws", "~/.npmrc", "~/.netrc", "~/.git-credentials",
              "~/.docker/config.json", "~/.config/gh", "~/.config/gcloud"]
    return list(dict.fromkeys([*stores, *_brindle_secret_paths(), *chat_storage.denied_paths()]))


DISALLOWED_JOB_WRAPPERS = frozenset({
    "sh", "bash", "zsh", "dash", "ksh", "csh", "tcsh", "fish",
    "eval", "sudo", "doas", "su", "sandbox-exec", "bwrap", "nohup", "tmux",
})
DISALLOWED_JOB_FLAGS = frozenset({
    "--dangerously-skip-permissions",
    "--dangerously-bypass-approvals-and-sandbox",
    "--dangerously-bypass-hook-trust",
    "--no-sandbox",
    "BypassSandbox",
})


def validate_job_argv(argv: list[str] | tuple[str, ...]) -> str | None:
    """Return a refusal reason when ``argv`` uses a shell wrapper, escalation flag, or invalid token."""
    if isinstance(argv, (str, bytes)) or not argv:
        return "argv must be a non-empty list of strings (shell command strings are disallowed in v1)"
    for token in argv:
        if not isinstance(token, str) or "\x00" in token:
            return "argv elements must be valid non-null strings"
        if token in DISALLOWED_JOB_FLAGS or any(token.startswith(f + "=") for f in DISALLOWED_JOB_FLAGS):
            return f"escalation flag {token!r} is disallowed in run_job; run in the worker's native shell"
    prog = os.path.basename(argv[0].strip())
    if not prog:
        return "executable name must not be empty"
    if prog in DISALLOWED_JOB_WRAPPERS:
        return f"shell or privilege wrapper {prog!r} is disallowed in run_job v1; run in the worker's native shell"
    if prog == "env" and any(a in ("-S", "--split-string") for a in argv[1:]):
        return "env -S split strings are disallowed in run_job v1; run in the worker's native shell"
    return None


def lossless_job_command(argv: list[str] | tuple[str, ...]) -> str:
    """Lossless shell-quoted representation of ``argv`` where distinct argument boundaries never collide."""
    return shlex.join(str(a) for a in argv)


_SEEDED_CREDENTIAL_READ_RULES: dict[str, tuple[str, str]] = {
    "d-ssh": ("glob", "~/.ssh*"),
    "d-aws": ("glob", "~/.aws*"),
    "d-gnupg": ("glob", "~/.gnupg*"),
    "d-daemon": ("glob", "*/.brindle/daemon.json*"),
    "d-env": ("glob", "*/.env*"),
    "d-env-rel": ("glob", ".env*"),
}


def _translate_read_deny_pattern(
    match: str,
    match_type: str,
    worktree_root: str | None,
    repo_root: str | None,
) -> tuple[list[str], str | None]:
    from brindle import guardrails

    raw = match.strip()
    if not raw or "\x00" in raw:
        return [], "empty or invalid read deny pattern cannot be translated to the OS sandbox"
    parts = raw.replace("\\", "/").split("/")
    if ".." in parts:
        return [], f"read deny pattern {match!r} contains parent traversal and cannot be translated to the OS sandbox"
    expanded = os.path.expanduser(raw)
    if expanded.startswith("~"):
        return [], f"read deny pattern {match!r} uses an unknown home directory and cannot be translated"

    if match_type == "exact":
        if any(c in expanded for c in "*?["):
            return [], f"read exact deny rule {match!r} contains wildcard characters and cannot be translated"
        if os.path.isabs(expanded):
            return [expanded], None
        roots = [r for r in (worktree_root, repo_root) if r]
        if not roots:
            return [], f"relative read deny rule {match!r} cannot be resolved without a worktree root"
        return [os.path.join(r, expanded) for r in dict.fromkeys(roots)], None

    if match_type == "prefix":
        if any(c in expanded for c in "*?[") or not expanded.endswith(("/", os.sep)):
            return [], (
                f"read prefix deny rule {match!r} is not a directory boundary and cannot be enforced as an OS subpath; "
                "run in the worker's native shell"
            )
        trimmed = expanded.rstrip("/\\")
        if not trimmed:
            return ["/"], None
        if os.path.isabs(trimmed):
            return [trimmed], None
        roots = [r for r in (worktree_root, repo_root) if r]
        if not roots:
            return [], f"relative read prefix deny rule {match!r} cannot be resolved without a worktree root"
        return [os.path.join(r, trimmed) for r in dict.fromkeys(roots)], None

    if match_type == "glob":
        if os.path.isabs(expanded):
            prefix = guardrails._literal_prefix(expanded)
            rest = expanded[len(prefix):]
            if rest in ("*", "**") and (prefix == "/" or prefix.endswith("/")):
                return [prefix.rstrip("/") or "/"], None
            if rest == "" and not any(c in expanded for c in "*?["):
                return [expanded.rstrip("/") or "/"], None
            return [], (
                f"read glob deny rule {match!r} cannot be expressed as safe OS directory denies; "
                "run in the worker's native shell"
            )
        if not worktree_root:
            return [], f"relative read glob deny rule {match!r} cannot be resolved without a worktree root"
        resolved, err = guardrails.resolve_scope_roots(worktree_root, [raw])
        if err is not None:
            return [], (
                f"read glob deny rule {match!r} cannot be expressed as safe OS directory denies ({err}); "
                "run in the worker's native shell"
            )
        out = list(resolved)
        if repo_root and os.path.realpath(repo_root) != os.path.realpath(worktree_root):
            repo_res, repo_err = guardrails.resolve_scope_roots(repo_root, [raw])
            if repo_err is None:
                out.extend(r for r in repo_res if r not in out)
        return out, None

    return [], (
        f"read deny rule with match_type {match_type!r} ({match!r}) cannot be translated to the OS sandbox; "
        "run in the worker's native shell"
    )


def job_read_deny_paths(
    repo_root: str | None = None,
    worktree_root: str | None = None,
    profile=None,
) -> tuple[tuple[str, ...], str | None]:
    """Return ``(denied_paths, refusal_reason)`` for a sandboxed job.

    Fails closed when any read-deny rule or saved deny cannot be translated
    into an enforceable OS sandbox boundary.
    """
    if profile is not None and invalid_profile_rules(profile):
        return (), (
            f"profile {getattr(profile, 'name', '')!r} has malformed permission_denies entries; "
            "run in the worker's native shell"
        )
    raw_paths = list(credential_paths())
    for env_key in (
        "GH_CONFIG_DIR",
        "AWS_SHARED_CREDENTIALS_FILE",
        "AWS_CONFIG_FILE",
        "GOOGLE_APPLICATION_CREDENTIALS",
        "CLOUDSDK_CONFIG",
        "GNUPGHOME",
        "DOCKER_CONFIG",
        "NPM_CONFIG_USERCONFIG",
        "KUBECONFIG",
    ):
        if val := os.environ.get(env_key):
            raw_paths.append(val)
    if xdg := os.environ.get("XDG_CONFIG_HOME"):
        raw_paths.extend([os.path.join(xdg, "gh"), os.path.join(xdg, "gcloud")])
    if worktree_root:
        raw_paths.append(os.path.join(worktree_root, ".env"))
    if repo_root:
        raw_paths.append(os.path.join(repo_root, ".env"))

    store = load_store()
    if store.blocking_rules:
        return (), "permission store contains unreadable blocking rules; run in the worker's native shell"

    rules = [*all_rules(repo_root), *(profile_rules(profile) if profile is not None else [])]
    now = time.time()
    for rule in rules:
        if rule.kind != "read" or rule.decision != "deny" or rule.expired(now):
            continue
        if rule.repo_root and repo_root and os.path.realpath(rule.repo_root) != os.path.realpath(repo_root):
            continue
        if rule.exclusions:
            return (), (
                f"read deny rule {rule.describe()} has exclusions that cannot be translated to the OS sandbox; "
                "run in the worker's native shell"
            )
        if _SEEDED_CREDENTIAL_READ_RULES.get(rule.id) == (rule.match_type, rule.match):
            continue
        translated, err = _translate_read_deny_pattern(rule.match, rule.match_type, worktree_root, repo_root)
        if err is not None:
            return (), err
        raw_paths.extend(translated)

    for saved in store.saved:
        if saved.kind != "read" or saved.decision != "deny" or saved.expired(now):
            continue
        if saved.repo and repo_root and os.path.realpath(saved.repo) != os.path.realpath(repo_root):
            continue
        match_type = "glob" if any(c in saved.pattern for c in "*?[") else "exact"
        translated, err = _translate_read_deny_pattern(saved.pattern, match_type, worktree_root, repo_root)
        if err is not None:
            return (), err
        raw_paths.extend(translated)

    seen: dict[str, None] = {}
    for p in raw_paths:
        full = os.path.normpath(os.path.expanduser(str(p)))
        real = _realpath(full)
        seen.setdefault(full, None)
        seen.setdefault(real, None)
    return tuple(seen), None


# C:\ as Windows or Git Bash names it, or a folder at its top (C:\Windows), as / and /usr are elsewhere.
_DRIVE_ROOT = re.compile(r"(?:[A-Za-z]:|/[A-Za-z])[\\/]*\*?|(?:[A-Za-z]:|/[A-Za-z])[\\/]+[^\\/]+[\\/]?")


def _slashed(path: str) -> str:
    """``path`` (or text that holds paths) as the credential checks compare
    it: as it is, except on Windows, where case, the kind of slash, a dot at a
    name's end and a file's default stream change nothing, and Git Bash writes
    C:\\Users as /c/Users. There, every drive's Users folder is /Users."""
    if not pidctl.WINDOWS:
        return path
    path = re.sub(r"::\$\w+", "", re.sub(r"[\\/]+", "/", path).lower())
    path = re.sub(r"(?<=[^./ ])[. ]+(?=/|$)", "", re.sub(r"^/[?.]/", "", path))
    path = re.sub(r"\$(\{?)home\b", r"$\1HOME", path)     # a variable the checks look for
    # Both at once when Python put its own drive before Git Bash's; neither for the current drive.
    return re.sub(r"(?<![a-z0-9])(?:[a-z]:)?(?:/[a-z])?/users/", "/Users/", path)


def _credential_store(rel: str) -> bool:
    """Whether ``rel``, a path relative to a home, is a credential store, is
    under one, or holds one (~/.docker); a pattern (.s*h, .aws/cred*) counts
    when it can match one."""
    parts = [p for p in rel.split("/") if p and p != "."]
    if not parts:
        return False
    # Every store starts with a dot, which a shell pattern matches only by a literal
    # one: ~/* and $d/* never select one, .s*h and .* do.
    if re.search(r"[*?\[]", parts[0]) and not parts[0].startswith("."):
        return False
    for store in (*_CREDENTIAL_DIRS, *_CREDENTIAL_FILES):
        names = store.split("/")
        if all(fnmatch.fnmatchcase(name, pattern) for name, pattern in zip(names, parts)):
            return True
    return False


def _credential_file(req: Request, part: ShellPart, name: str) -> bool:
    """Recognizable credential stores, including patterns and uncertain cwd reads."""
    if part.cwd is None and any(_credential_file(req, replace(part, cwd=place, places=[]), name)
                                for place in part.places):
        return True    # cd ~; cat .aws/credentials: wherever it may run
    if pathkeys.windows() and re.search(r"[|<>]", name.replace('"', "").replace("'", "")):
        return False   # no Windows file has | < or > in its name: prose (grep "~/.ssh\|~/.aws")
    # The shell reader already decoded literal words. Quotes left in a filename
    # belong to it, so check that file before the credential spelling heuristics.
    operand = os.path.join(part.cwd or "", name)
    if os.path.isabs(operand) and os.path.lexists(operand):
        from brindle import chat_storage

        if chat_storage.protected(operand):
            return True
    return any(_credential_file_under(req, part, name, home) for home in _homes(every=True))


def _credential_file_under(req: Request, part: ShellPart, name: str, home: str) -> bool:
    """_credential_file, with ``home`` as what ``~`` and ``$HOME`` stand for."""
    # The credential scan keeps a word as written: quotes in place, $HOME unexpanded.
    written = _HOME_REFERENCE.sub(lambda _: home, name.replace('"', "").replace("'", ""))
    # A quoted ~ is literal to the shell; it is read as the home anyway when the word is
    # a path ('~'/.ssh/id_rsa: fail closed), not when it is a pattern or prose
    # (grep "~/.ssh\|~/.aws" tests/).
    quoted_tilde = written.startswith("~") and written != name
    name = written if quoted_tilde and not _TILDE_PATH.fullmatch(written) else _expand_home(written, home)
    if name.startswith("~"):    # ~user, for a user this host doesn't know: still a home
        return _credential_store(_slashed(name).partition("/")[2])
    # On Windows compared by paths.match_key (any case or slash, and \\?\C:\x or \??\C:\x is C:\x),
    # then as every credential check compares a path (_slashed: Git Bash's /c/Users is /Users).
    # Both, as each asks its own "is this Windows" (sys.platform, pidctl.WINDOWS): a store
    # seen by either is seen.
    def key(path: str) -> str:
        return _slashed(pathkeys.match_key(path))

    name = pathkeys.unprefixed(name)
    full = os.path.normpath(os.path.join(part.cwd or "", name))
    home = key(home)
    spellings = {key(full)}
    # \\localhost\c$\Users\me\.ssh is C:\Users\me\.ssh (paths.drive_form).
    spellings |= {key(drive) for p in (name, full) if (drive := pathkeys.drive_form(p))}
    # On Windows a POSIX absolute path (/proc/self/environ, /root/.aws) is Git Bash's own (MSYS2
    # has /proc and its own root), not the current drive's, though it arrives joined to the drive
    # (C:\proc\self\environ): the path without the drive is checked too.
    if pathkeys.windows():
        spellings |= {p[2:] for p in spellings if re.match(r"[a-z]:/", p)}
        # Joined to a UNC folder (\\server\share\repo) it has no drive to strip: the word as written.
        if re.match(r"[\\/](?![\\/])", name):
            spellings.add(key(posixpath.normpath(name.replace("\\", "/"))))
    for path in spellings:
        if fnmatch.fnmatch(path, "/proc/*/environ") or part.cwd is None and name == "environ":
            return True
        if any(path == p or path.startswith(p + "/") for p in map(key, _brindle_secret_paths())):
            return True
        if path.startswith(home + "/") and _credential_store(path[len(home) + 1:]):
            return True
        if (other := _OTHER_HOME.match(path)) and _credential_store(path[other.end() + 1:]):
            return True
    return (key(full).rpartition("/")[2] == ".env"
            and (part.cwd is None or not req.worktree or _inside(full, req.worktree) is None))


def _argument_paths(word: str) -> list[str]:
    """The paths an argument may name: itself; a value attached to a short
    option after any number of its letters (-T/path, -o~/x, -sT/path, -d@path);
    and in each, what follows an ``@`` (curl -d @file, -F name=@file) or an
    ``=`` (--upload-file=file, if=file)."""
    candidates = [word]
    if (letters := re.match(r"-([A-Za-z]+)", word)) and not word.startswith("--"):
        candidates += [word[1 + count:] for count in range(1, len(letters.group(1)) + 1)]
    paths = []
    for candidate in candidates:
        paths.append(candidate)
        if "=" in candidate:
            paths.append(candidate.partition("=")[2])
        if "@" in candidate:
            paths.append(candidate.partition("@")[2])
    return paths


# A word's prefix only the run knows ($X, ${X}, $(...), `...`), maybe quoted.
_UNRESOLVED_PREFIX = re.compile(r"""^["']?(?:\$\w+|\$\{[^}]*\}|\$\([^)]*\)|`[^`]*`)["']?(?=/)""")


def _unresolved_store(word: str) -> bool:
    """A word whose unresolved prefix may be a home ($d/.npmrc, $(echo ~)/.aws/
    credentials): what follows it names a store, so the word may."""
    found = _UNRESOLVED_PREFIX.match(word)
    return found is not None and _credential_store(word[found.end():].replace('"', "").replace("'", ""))


def _touches_credentials(req: Request, part: ShellPart, words: list[str]) -> bool:
    """Whether a command names a credential store in any argument or redirection,
    resolved where the shell's reading is known (_Flattener resolves $HOME, ~ and
    the command's own assignments first) and taken as written otherwise."""
    # The words as written (variables and ~ resolved, a pattern still a pattern): the names
    # the splitter expands a pattern to include dot entries a shell's glob skips.
    operands = [*part.written[1:], *part.reads, *part.writes]
    return any(_credential_file(req, part, path) or _unresolved_store(path)
               for word in operands for path in _argument_paths(word))


def _harmless_check(req: Request, part: ShellPart, words: list[str]) -> bool:
    """A listing or metadata check (_HARMLESS_CHECKS) whose every redirection
    resolves to a path that is no store: ``ls > ~/.ssh/authorized_keys``
    truncates one, and so may ``ls > "$f"`` with f bound to it by a loop."""
    return (bool(words) and os.path.basename(words[0]) in _HARMLESS_CHECKS
            and not any(path in part.unresolved or _credential_file(req, part, path)
                        for path in [*part.reads, *part.writes]))


_INTERPRETERS = frozenset({"python", "pypy", "node", "ruby", "perl", "php", "osascript", "deno", "bun", "lua",
                           "Rscript", "irb", "swift"})
# A credential store named in an interpreter's inline code (_credential_file's, as text).
_CREDENTIAL_TEXT = re.compile(r"\.aws\b|\.npmrc|\.netrc|\.git-credentials|\.docker\W+config\.json"
                              r"|\.ssh\b|\.gnupg\b|\.config\W+(?:gh|gcloud)\b|/environ\b")
# A credential path as written in text brindle can't resolve (an interpreter's
# inline code, a script the splitter can't read): under a home, spelled with
# a tilde, $HOME or the home's path.
_CREDENTIAL_PATH_TEXT = (
    r"(?:~[A-Za-z0-9_.-]*|\$\{HOME\}|\$HOME|/Users/[^/\s'\"]+|/home/[^/\s'\"]+|/var/root|/root|%s)"
    r"/(?:\.ssh|\.gnupg|\.aws|\.npmrc|\.netrc|\.git-credentials|\.docker/config\.json|\.config/gh|\.config/gcloud)"
    r"(?![A-Za-z0-9_.-])|/proc/[^/\s]*/environ\b")


@functools.lru_cache(maxsize=4)
def _credential_path_text(home: str) -> re.Pattern:
    return re.compile(_CREDENTIAL_PATH_TEXT % re.escape(home))


def _names_store_in_text(command: str) -> bool:
    """Whether unresolvable text names a store: a home store in any spelling,
    or one of brindle's own by its path or, under the home, by ``~/``, ``$HOME/``
    or ``${HOME}/`` (as an interpreter's expanduser would read it)."""
    command = _slashed(command)
    return (any(_credential_path_text(home).search(command) for home in _every_home())
            or _names_paths_in_text(command, _brindle_secret_paths()))


def _names_paths_in_text(command: str, paths: list[str] | tuple[str, ...]) -> bool:
    for home in _every_home():
        for path in map(_slashed, paths):
            spellings = [re.escape(path)]
            if path.startswith(home + "/"):
                spellings.append(r"(?:~|\$HOME|\$\{HOME\})/" + re.escape(path[len(home) + 1:]))
            if any(re.search(s + r"(?![A-Za-z0-9_.-])", command) for s in spellings):
                return True
    return False


def _every_home() -> list[str]:
    """Every home a credential check holds under, as _slashed spells them:
    Python's, and on Windows also $HOME and the shell's (_homes, _shell_home)."""
    return list(dict.fromkeys(_slashed(h) for h in (*_homes(every=True), _shell_home())))


# Disguised credential reads: a path brindle can't resolve that could still be a
# store. Its unknown pieces stand for anything (_UNKNOWN), a dot included.
_UNKNOWN = "\0"
_EXPANSION = re.compile(r"\$\((?:[^()]|\([^()]*\))*\)|`[^`]*`|\$\{[^}]*\}|\$(?:[A-Za-z_]\w*|[0-9@*#?$!-])")
_LITERAL = "\1"    # a quoted or escaped * ? [: matches only itself, which no store name holds
# A path under a home in inline code brindle can't resolve.
_HOME_PATH_TEXT = (r"(?:(?<![\w$.~/-])~[A-Za-z0-9_.-]*|\$\{HOME\}|\$HOME(?!\w)|/Users/[^/\s'\"]+|/home/[^/\s'\"]+"
                   r"|/var/root|/root|%s)(/[^\s;|&()<>]*)")
# What separates two pieces of an inline program's string: + (Python, JS, Ruby), . (Perl, PHP),
# .. (Lua), nothing (Python's 'a' 'b'); a comma (os.path.join) joins them as a path.
_STRING_JOIN = re.compile(r"""(['"`])\s*(\+|\.\.?|,)?\s*(['"`])""")
# Programs whose words name no file they read.
_NAMES_NOTHING = frozenset({*_HARMLESS_CHECKS, "cd", "pushd", "echo", "printf", "shopt", "set", "export"})


def _reaches_store(rel: str, dotglob: bool = False) -> bool:
    """Whether ``rel``, under a home, may be a store once its unknown pieces
    (_UNKNOWN) and pattern characters take any value: an unknown may hold a
    dot or a slash, a pattern selects a dot entry only with dotglob."""
    parts = [p for p in rel.split("/") if p and p != "."]
    for store in (*_CREDENTIAL_DIRS, *_CREDENTIAL_FILES):
        for name, pattern in zip(store.split("/"), parts):
            if pattern == _UNKNOWN:
                return True    # a whole component only the run knows: any path from here on
            if not (pattern.startswith((".", _UNKNOWN)) or dotglob) and re.search(r"[*?\[]", pattern):
                break
            if not fnmatch.fnmatchcase(name, pattern.replace(_UNKNOWN, "*")):
                break
        else:
            if parts:
                return True
    return False


def _home_relative(text: str, cwd: str | None) -> str | None:
    """``text`` (unknowns as _UNKNOWN, quotes gone) relative to a home it may be
    under, or None: ~ and ~user, a home's path, an unknown prefix ($d/...)."""
    if text.startswith("~"):
        return text.partition("/")[2] if "/" in text else None
    if text.startswith(_UNKNOWN + "/"):
        # $d/.a$x may be a home's; $TMPDIR/$f names nothing more than any $f does.
        return None if text[2:].startswith(_UNKNOWN) else text[2:]
    path = _slashed(os.path.normpath(os.path.join(cwd, text)) if cwd else text)
    for home in _every_home():
        if path.startswith(home + "/"):
            return path[len(home) + 1:]
    if other := _OTHER_HOME.match(path):
        return path[other.end() + 1:]
    return None


def _word_shape(word: str) -> str:
    """A word as written, as the shell reads it: quotes gone, $HOME and ${HOME}
    the home, any other expansion _UNKNOWN, a quoted or escaped pattern
    character _LITERAL; in single quotes ('$HOME/$f') everything is literal,
    and only an unquoted leading ~ is a home."""
    home = _shell_home()
    out: list[str] = []
    i, quote = 0, None
    while i < len(word):
        c = word[i]
        if quote == "'":
            quote = None if c == "'" else quote
            out.append("" if c == "'" else _LITERAL if c in "*?[" or c == "~" and not out else c)
            i += 1
        elif c == "\\" and i + 1 < len(word):
            following = word[i + 1]
            escaped = quote is None or following in '$`"\\'
            out.append((_LITERAL if following in "*?[" else following) if escaped else c + following)
            i += 2
        elif c == "'" and quote is None or c == '"':
            quote = None if quote == c else c
            i += 1
        elif c in "$`" and (found := _EXPANSION.match(word, i)):
            out.append(home if _HOME_REFERENCE.fullmatch(found.group()) else _UNKNOWN)
            i = found.end()
        else:
            out.append(_LITERAL if quote and c in "*?[" or c == "~" and (i or quote) and not out else c)
            i += 1
    return "".join(out)


def _word_reaches_store(part: ShellPart, word: str, dotglob: bool) -> bool:
    """A word only the run resolves ($1, $(...), a pattern) that may name a store."""
    text = _word_shape(word)
    if _UNKNOWN not in text and not re.search(r"[*?\[]", text):
        return False
    places = [part.cwd] if part.cwd is not None else part.places
    return any((rel := _home_relative(path, place)) is not None and _reaches_store(rel, dotglob)
               for path in _argument_paths(text) for place in places or [None])


def _part_reaches_store(part: ShellPart, dotglob: bool) -> bool:
    if not part.words or os.path.basename(part.words[0]) in _NAMES_NOTHING and not part.reads + part.writes:
        return False
    return any(_word_reaches_store(part, word, dotglob) for word in part.unresolved)


def _dotglob_after(part: ShellPart, dotglob: bool) -> bool:
    """Whether a pattern selects dot entries once ``part`` has run: bash's
    shopt -s/-u dotglob, zsh's setopt/unsetopt globdots (NO_GLOBDOTS turns it off)."""
    if not part.words:
        return dotglob
    program, args = os.path.basename(part.words[0]), part.words[1:]
    names = [a.lower().replace("_", "") for a in args if not a.startswith("-")]
    if program == "shopt" and "dotglob" in names:
        options = "".join(a[1:] for a in args if a.startswith("-"))
        return True if "s" in options else False if "u" in options else dotglob
    if program in ("setopt", "unsetopt") and ("globdots" in names or "noglobdots" in names):
        return (program == "setopt") == ("globdots" in names)
    return dotglob


def _text_reaches_store(text: str) -> bool:
    """Whether inline code names a home path that may be a store."""
    pattern = re.compile(_HOME_PATH_TEXT % "|".join(map(re.escape, _every_home())))
    for found in pattern.finditer(_slashed(text)):
        rel = re.sub(r"[\"'\\]", "", _EXPANSION.sub(_UNKNOWN, found.group(1)))
        if _reaches_store(rel):
            return True
    return False


def _code_reaches_store(code: str) -> bool:
    """An interpreter's inline code that spells a store in pieces ('/.a' + 'ws')."""
    joined = _STRING_JOIN.sub(lambda m: "/" if m.group(2) == "," else "", code)
    joined = re.sub(r"\$\{|[}'\"`]", "", joined)
    return bool(_CREDENTIAL_TEXT.search(joined)) or _names_store_in_text(joined) or _text_reaches_store(joined)


def _credential_options(args: list[str], valued: set[str]) -> tuple[list[str], set[str]]:
    """CLI operands and option names, excluding the values options consume."""
    operands, options = [], set()
    index = 0
    while index < len(args):
        arg = args[index]
        index += 1
        if arg == "--":
            operands.extend(args[index:])
            break
        if arg.startswith("--"):
            name, equals, _ = arg.partition("=")
            options.add(name)
            index += name in valued and not equals
        elif arg.startswith("-") and arg != "-":
            for pos, char in enumerate(arg[1:], 2):
                name = "-" + char
                options.add(name)
                if name in valued:
                    index += pos == len(arg)
                    break
        else:
            operands.append(arg)
    return operands, options


# Credential-printing command paths, with each CLI's options that take a value and those that don't.
_CLI_CREDENTIALS = {
    "gh": ((("auth", "token"), ("auth", "git-credential")),
           {"-R", "--repo", "-h", "--hostname", "-u", "--user"},
           {"--help", "--secure-storage", "--insecure-storage", "-t", "--show-token", "-a", "--active"}),
    "gcloud": ((("auth", "print-access-token"), ("auth", "print-identity-token"),
                ("auth", "application-default", "print-access-token")),
               {"--project", "--account", "--configuration", "--billing-project", "--impersonate-service-account",
                "--format", "--verbosity", "--flags-file", "--access-token-file", "--trace-token", "--lifetime",
                "--filter", "--limit", "--page-size", "--sort-by", "--scopes", "--audiences"},
               {"-q", "--quiet", "--log-http", "--no-log-http", "--user-output-enabled",
                "--no-user-output-enabled", "-h", "--help"}),
    "aws": ((("configure", "export-credentials"),),
            {"--profile", "--region", "--endpoint-url", "--output", "--query", "--color", "--ca-bundle",
             "--cli-binary-format", "--format", "--cli-read-timeout",
             "--cli-connect-timeout"},
            {"--debug", "--no-verify-ssl", "--no-paginate", "--no-sign-request", "--no-cli-pager",
             "--cli-auto-prompt", "--no-cli-auto-prompt", "--version"}),
}


def _command_path(args: list[str], valued: set[str], flags: set[str], target: tuple[str, ...]) -> bool:
    """Whether ``args`` may select ``target`` as the command path: an option
    neither set knows may or may not consume the word after it."""
    words: list[tuple[str, bool]] = []    # (operand, maybe an unknown option's value)
    index, maybe = 0, False
    while index < len(args):
        arg = args[index]
        index += 1
        if arg == "--":
            words.extend((a, False) for a in args[index:])
            break
        if arg.startswith("--"):
            name, equals, _ = arg.partition("=")
            index += name in valued and not equals
            maybe = not equals and name not in valued and name not in flags
            continue
        if arg.startswith("-") and arg != "-":
            # Left to right: the first option that takes a value ends the cluster, with the
            # rest of the word as its value or, when nothing follows, the next word. An
            # unknown option may itself take the rest, so a later one's value is a maybe.
            unknown, consumes, ended = False, False, False
            for pos, char in enumerate(arg[1:], 2):
                if "-" + char in valued:
                    consumes, ended = pos == len(arg), True
                    break
                unknown |= "-" + char not in flags
            index += consumes and not unknown
            maybe = unknown and (consumes or not ended and "-" + arg[-1] not in flags)
            continue
        words.append((arg, maybe))
        maybe = False

    def match(at: int, want: int) -> bool:
        if want == len(target):
            return True
        if at == len(words):
            return False
        word, skippable = words[at]
        return (word == target[want] and match(at + 1, want + 1)
                or skippable and match(at + 1, want))
    return match(0, 0)


def _shell_command_index(args: list[str]) -> int | None:
    """Find a shell's command string after actual options, never inside --norc."""
    index, command_string = 0, False
    while index < len(args):
        arg = args[index]
        if arg == "--":
            index += 1
            break
        if arg.startswith("--"):
            name, equals, _ = arg.partition("=")
            index += 2 if name in ("--rcfile", "--init-file") and not equals else 1
        elif arg.startswith(("-", "+")) and len(arg) > 1:
            for pos, char in enumerate(arg[1:], 2):
                command_string |= arg[0] == "-" and char == "c"
                if char in "oO":
                    index += pos == len(arg)
                    break
            index += 1
        else:
            break
    return index if command_string and index < len(args) else None


def _check_shell_text(text: str, check: Callable[[str], bool], plain: bool = False) -> bool:
    # The scan keeps a double-quoted word's \$, \` and \\ as written; the shell hands the
    # inner one $, ` and \ ("cat \"\$HOME/.a\"\"ws/x\""). Either reading may be the run's.
    if check(text):
        return True
    decoded = re.sub(r"\\([$`\\])", r"\1", text)
    return not plain and decoded != text and check(decoded)


def _credential_words(req: Request, part: ShellPart, words: list[str], depth: int,
                      references: list[tuple[str, ...]] | None = None, plain: bool = False) -> bool:
    """Classify output, unwrapping only commands that actually execute their operands
    (``plain``: without prints_credentials' disguised-read checks)."""
    if not words or depth > 30:
        return False
    if references is None:
        references = part.references
    program, args = os.path.basename(words[0]), words[1:]
    if program in ("command", "builtin", "exec", "sudo", "doas", "env", "nohup"):
        index = 0
        valued = {"-u", "--unset", "-C", "--chdir"} if program == "env" else {
            "-u", "-g", "-h", "-p", "-C", "-T", "--user", "--group", "--host", "--prompt"}
        if program in ("command", "builtin", "nohup"):
            valued = set()
        while index < len(args):
            arg = args[index]
            if arg == "--":
                index += 1
                break
            if (program == "env" and arg in ("--help", "--version")
                    or program == "command" and arg.startswith("-") and re.search("[vV]", arg[1:])):
                return False
            if program == "env" and arg in ("-S", "--split-string") and index + 1 < len(args):
                try:
                    split = shlex.split(args[index + 1])
                except ValueError:
                    return False
                tokens = _script_tokens(args[index + 1], credential_scan=True) or []
                refs = [tuple(ref[2] for ref in t[1].refs) for t in tokens if t[0] == "word"]
                return _credential_words(req, part, ["env", *split, *args[index + 2:]], depth + 1,
                                         [(), *refs, *references[index + 3:]], plain)
            if arg in valued:
                index += 2
            elif arg.startswith("-") or program == "env" and _ASSIGNMENT.match(arg):
                index += 1
            else:
                break
        return (program == "env" and index >= len(args)
                or _credential_words(req, part, args[index:], depth + 1, references[index + 1:], plain))
    if program in ("sh", "bash", "zsh", "dash", "ksh") and (at := _shell_command_index(args)) is not None:
        def nested(text: str) -> bool:
            return prints_credentials(replace(req, command=text, cwd=part.cwd or ""), depth + 1, plain=plain)

        if _check_shell_text(args[at], nested, plain):
            return True
    if program in _HARMLESS_CHECKS:
        # Reveals no content; only a redirection into a store touches one (a target only the
        # run knows is prints_credentials' whole-command question, when a store is named).
        return any(_credential_file(req, part, path) for path in [*part.reads, *part.writes])
    if any(_SECRET_FLAG.match(arg) for arg in args) or _touches_credentials(req, part, words):
        return True
    # brindle's own GitHub sign-in, as git's helper is given it (brindle.github_connect): the
    # helper run by hand, under whatever program starts brindle, or its route on the daemon.
    if any(arg == _GITHUB_HELPER or _GITHUB_HELPER_ROUTE in arg or _GITHUB_REQUEST_ROUTE in arg for arg in args):
        return True
    if program == "printenv":
        if any(a in ("--help", "--version") for a in args):
            return False
        names = [a for a in args if not a.startswith("-")]
        return not names or any(_secret_name(a) for a in names)
    if program in ("echo", "printf"):
        if program == "printf" and args and args[0] == "-v":
            return False
        # Only output arguments count; assignments and wrapper operands don't print.
        return any(_secret_name(name) for refs in references[1:] for name in refs)
    if program == "set":
        return not args    # with arguments it sets options (-x traces) or positional parameters
    if program in ("export", "declare", "typeset"):
        options = "".join(a[1:] for a in args if a.startswith("-"))
        operands = [a for a in args if not a.startswith("-")]
        return not args or (not operands and ("p" in options or "x" in options))
    if program == "tmux":
        index = 0
        while index < len(args) and args[index].startswith("-"):
            index += 2 if args[index] in ("-L", "-S", "-f", "-c", "-T") else 1
        # tmux also accepts multiple commands separated by a literal semicolon.
        commands = [args[index:]]
        commands += [args[i + 1:] for i, a in enumerate(args) if a == ";"]
        return any(c and (c[0] in ("showenv", "show-environment", "show-env")
                          or "show-environment".startswith(c[0]) and c[0].startswith("show"))
                   for c in commands)
    if program == "ps":
        # BSD e prints the environment; POSIX -e only selects all processes.
        index = 0
        while index < len(args):
            arg = args[index]
            if arg in ("-o", "-O", "-p", "-t", "-u", "-U", "-G", "--format", "--pid", "--user"):
                index += 2
                continue
            if (not arg.startswith("-") and re.fullmatch(r"[a-zA-Z]+", arg) and "e" in arg
                    or arg.startswith("-") and "E" in arg):
                return True
            index += 1
        return False
    if program in _CLI_CREDENTIALS:
        targets, valued, flags = _CLI_CREDENTIALS[program]
        if any(_command_path(args, valued, flags, target) for target in targets):
            return True
        # gh auth status -t is --show-token (the long form _SECRET_FLAG catches anywhere).
        return (program == "gh" and "-t" in _credential_options(args, valued)[1]
                and _command_path(args, valued, flags, ("auth", "status")))
    if program == "git":
        # Inspect only the selected subcommand: push/fetch may use helpers internally.
        valued = {"-c", "-C", "--git-dir", "--work-tree", "--namespace", "--config-env", "--super-prefix"}
        index = 0
        while index < len(args) and args[index].startswith("-"):
            option = args[index]
            index += 2 if option in valued else 1
            if option == "--":
                break
        if index >= len(args):
            return False
        program, args = "git-" + args[index], args[index + 1:]
        if program == "git-credential":
            return _command_path(args, set(), set(), ("fill",))
    if program.startswith("git-credential-"):
        # Helpers define their own options. An option or an unclear action must
        # fail closed; only a lone, known non-reading action is unambiguous.
        return args not in (["store"], ["erase"], ["exit"])
    if program == "security":
        operands, options = _credential_options(args, {"-a", "-c", "-C", "-d", "-D", "-j", "-l", "-p", "-s", "-t"})
        return (bool(operands) and operands[0] in ("find-generic-password", "find-internet-password")
                and bool(options & {"-w", "-g"}))
    if program == "dd":
        inputs = [arg[3:] for arg in args if arg.startswith("if=")]
        return any(_credential_file(req, part, name) for name in [*inputs, *part.reads])
    if program in (*READERS, "awk", "less", "more", "strings", "od", "xxd"):
        return any(_credential_file(req, part, name) for name in [*words[1:], *part.written[1:], *part.reads])
    if re.sub(r"[\d.]+$", "", program) in _INTERPRETERS:
        # Code given inline (python -c, node -e ...) that names a credential store reads it.
        return any(_CREDENTIAL_TEXT.search(arg) or _names_store_in_text(arg)
                   or not plain and _code_reaches_store(arg) for arg in args)
    return False


# A supervisor's sandbox (providers._codex_sandbox) has network access, and with it
# the local sockets of servers that act outside it: the person's tmux server (where
# brindle's own sessions run), Docker and the SSH agent. Like a Claude supervisor's,
# what it may ask of them is brindle's rules' to decide (control_socket).
_SOCKET_PROGRAMS = ("tmux", "docker", "docker-compose", "ssh-add")
# tmux commands that only read the server's state, by full name or alias. tmux also
# runs a unique prefix of any name, so nothing else is taken as one of these.
_TMUX_READONLY = frozenset({
    "list-sessions", "ls", "list-windows", "lsw", "list-panes", "lsp", "list-clients", "lsc",
    "list-buffers", "lsb", "list-keys", "lsk", "list-commands", "lscm", "show-options", "show",
    "show-window-options", "showw", "show-messages", "showmsgs", "show-hooks", "has-session", "has",
    "display-message", "display",
})
CONTROL_SOCKET = ("a supervisor can't run Docker, ssh-add or tmux commands other than listing and showing: "
                  "they reach servers that act outside its sandbox. Ask the person to run it")


def _tmux_controls(args: list[str]) -> bool:
    """Whether tmux with ``args`` may do more than read its server's state: no
    command (a new session), one outside _TMUX_READONLY in any of its
    ``;``-separated commands, a format that runs a shell command (``#(...)``),
    display-message -I (input into a pane), -c (a shell command) or -C
    (control mode, which runs commands read from its input)."""
    index = 0
    while index < len(args) and args[index].startswith("-") and len(args[index]) > 1:
        arg = args[index]
        index += 1
        if arg == "--":
            break
        for at, char in enumerate(arg[1:], 1):
            if char in "cC":
                return True
            if char in "fLST":    # its value is the rest of the word, else the next one
                index += at == len(arg) - 1
                break
    # A word ending in ; (not \;) ends a command, as tmux splits its arguments.
    commands: list[list[str]] = [[]]
    for word in args[index:]:
        if word.endswith(";") and not word.endswith("\\;"):
            commands[-1] += [word[:-1]] if word[:-1] else []
            commands.append([])
        else:
            commands[-1].append(word[:-2] + ";" if word.endswith("\\;") else word)
    commands = [c for c in commands if c]
    if not commands:
        return True
    for name, *rest in commands:
        if (name not in _TMUX_READONLY or any("#(" in word for word in rest)
                or name in ("display-message", "display") and any(
                    re.fullmatch(r"-[A-Za-z]*I[A-Za-z]*", word) for word in rest)):
            return True
    return False


# xargs's short options (GNU's and BSD's), clustered as getopt reads them: those that take a
# value (the rest of the word, else the next word), those that take none, and those whose
# value can only be attached (-e, -i, -l). Then the long ones: a value, none, attached only.
_XARGS_VALUED = frozenset("aEIJLRSnPsd")
_XARGS_FLAGS = frozenset("0rtpxo")
_XARGS_ATTACHED = frozenset("eil")
_XARGS_LONG_VALUED = frozenset({"--arg-file", "--delimiter", "--max-args", "--max-procs", "--max-chars",
                                "--process-slot-var"})
_XARGS_LONG_FLAGS = frozenset({"--null", "--no-run-if-empty", "--verbose", "--interactive", "--exit",
                               "--open-tty", "--show-limits", "--eof", "--replace", "--max-lines"})
_FIND_RUNS = frozenset({"-exec", "-execdir", "-ok", "-okdir"})
# find's primaries (GNU and BSD) whose next word is their operand, never an action (-name -exec).
_FIND_OPERAND = frozenset({
    "-amin", "-anewer", "-atime", "-cmin", "-cnewer", "-ctime", "-fstype", "-gid", "-group", "-ilname", "-iname",
    "-inum", "-ipath", "-iregex", "-iwholename", "-links", "-lname", "-maxdepth", "-mindepth", "-mmin", "-mtime",
    "-name", "-newer", "-path", "-perm", "-regex", "-samefile", "-size", "-type", "-uid", "-used", "-user",
    "-wholename", "-xtype", "-context", "-fprint", "-fprint0", "-fls", "-printf", "-regextype", "-files0-from",
    "-Bmin", "-Bnewer", "-Btime", "-flags",
})
# find's options before its paths: alone (-H -L -P, BSD -E -X -d -s -x) or with a value (-D, BSD -f).
_FIND_LEADING = frozenset({"-H", "-L", "-P", "-E", "-X", "-d", "-s", "-x"})


# env's options that take a value (GNU and macOS: -P altpath, -L/-U user), short and long.
_ENV_VALUED = frozenset("uCPLUS")
_ENV_LONG_VALUED = frozenset({"--unset", "--chdir", "--split-string"})


def _env_runs(args: list[str]) -> list[str] | None:
    """The command ``env args`` runs; with a split string (-S, also in a
    cluster such as -iS), env again with the string's words, as env goes on
    reading options in them. None when it runs none or the string can't be read."""
    index = 0
    while index < len(args):
        arg = args[index]
        if arg == "--":
            index += 1
            break
        if arg == "-" or _ASSIGNMENT.match(arg):    # - is the old spelling of -i
            index += 1
            continue
        if not arg.startswith("-"):
            break
        text = None
        if arg.startswith("--"):
            name, equals, value = arg.partition("=")
            index += 2 if name in _ENV_LONG_VALUED and not equals else 1
            if name == "--split-string":
                text = value if equals else args[index - 1] if index - 1 < len(args) else ""
        else:
            index += 1
            for at, char in enumerate(arg[1:], 2):
                if char in _ENV_VALUED:
                    value = arg[at:]
                    if not value:
                        value = args[index] if index < len(args) else ""
                        index += 1
                    text = value if char == "S" else None
                    break
        if text is not None:
            try:
                return ["env", *shlex.split(text), *args[index:]]
            except ValueError:
                return None
    return args[index:] or None


def _runs_at(words: list[str]) -> list[list[str]]:
    """``words`` and every command it runs from an executable position: what
    env (_env_runs, its own reading), xargs (_xargs_runs), find's actions
    (_find_actions) or another plain wrapper (_unwrapped) runs. An operand
    that is only data (git commit -m docker) is never one. Each distinct argv
    is read once, so nested wrappers cost about their length, not 2^n."""
    runs: list[list[str]] = []
    seen: set[tuple[str, ...]] = set()
    todo: list[list[str]] = [words]
    while todo:
        words = todo.pop()
        while words and _ASSIGNMENT.match(words[0]):
            words = words[1:]
        if not words or tuple(words) in seen:
            continue
        seen.add(tuple(words))
        runs.append(words)
        program, args = os.path.basename(words[0]), words[1:]
        if program == "env":
            launched = [_env_runs(args)]
        elif program == "xargs":
            launched = _xargs_runs(args)
        elif program == "find":
            launched = _find_actions(args)
        else:
            launched = [_unwrapped(words)]
        todo += [command for command in launched if command]
    return runs


def _xargs_runs(args: list[str]) -> list[list[str]]:
    """The command ``xargs args`` runs. An option brindle doesn't know may take
    the next word as its value or not, so both readings go on (each position
    read once): the command may start at either place they lead."""
    starts: set[int] = set()
    seen: set[int] = set()
    todo = [0]
    while todo:
        index = todo.pop()
        if index in seen or index >= len(args):
            continue
        seen.add(index)
        arg = args[index]
        if arg == "--":
            starts.add(index + 1)
        elif not arg.startswith("-") or arg == "-":
            starts.add(index)
        elif arg.startswith("--"):
            name, equals, _ = arg.partition("=")
            if name in _XARGS_LONG_VALUED:
                todo.append(index + (1 if equals else 2))
            elif name in _XARGS_LONG_FLAGS:
                todo.append(index + 1)
            else:
                todo += [index + 1, index + 2]
        else:
            step = [index + 1]
            for at, char in enumerate(arg[1:], 2):
                if char in _XARGS_FLAGS:
                    continue
                if char in _XARGS_VALUED:
                    step = [index + (1 if arg[at:] else 2)]
                elif char not in _XARGS_ATTACHED:
                    step = [index + 1, index + 2]    # unknown: it may take the next word
                break
            todo += step
    return [args[start:] for start in sorted(starts) if start < len(args)]


def _find_actions(args: list[str]) -> list[list[str]]:
    """The commands find's -exec/-execdir/-ok/-okdir actions run: each to its
    ; (or a {} +), past the options before the paths and each primary's
    operand (-name -exec names a file; _FIND_OPERAND)."""
    index = 0
    while index < len(args) and (args[index] in _FIND_LEADING or args[index] in ("-D", "-f")
                                 or re.fullmatch(r"-O\d*", args[index])):
        index += 2 if args[index] in ("-D", "-f") else 1
    while index < len(args) and not args[index].startswith("-") and args[index] not in ("(", "!", ","):
        index += 1    # the paths
    actions = []
    while index < len(args):
        word = args[index]
        if word in _FIND_RUNS:
            end = next((i for i in range(index + 1, len(args))
                        if args[i] == ";" or args[i] == "+" and args[i - 1] == "{}"), len(args))
            actions.append(args[index + 1:end])
            index = end + 1
        elif word in _FIND_OPERAND or re.fullmatch(r"-newer[aBcmt]{2}", word):
            index += 2
        elif word == "-fprintf":
            index += 3
        elif word == "-depth" and index + 1 < len(args) and re.fullmatch(r"[-+]?\d+", args[index + 1]):
            index += 2    # BSD's -depth n
        else:
            index += 1
    return actions


def control_socket(req: Request) -> bool:
    """Whether a supervisor's shell command runs Docker, ssh-add or a tmux
    command that does more than read (_tmux_controls) from an executable
    position (_runs_at) of any part: a later one, a substitution's, sh -c's
    or eval's. A worker's or reviewer's request is never checked here."""
    if not req.supervisor or req.kind != "bash" or not req.command:
        return False
    argv = simple_argv(req.command)
    if argv is not None:
        segments = [argv]
    else:
        reader = _PartReader(req)
        try:
            reader.read(req.command)
        except ValueError:
            # What can't be read whole is still read part by part (env -S, xargs fed
            # input): the parts found so far, and the scan's, are each checked.
            reader.scan(req.command)
        segments = [part.words for part in reader.parts]
    for segment in segments:
        for words in _runs_at(segment):
            program = os.path.basename(words[0])
            if program in _SOCKET_PROGRAMS and (program != "tmux" or _tmux_controls(words[1:])):
                return True
    return False


def _storage_reader(req: Request) -> _PartReader:
    """Keep already read parts even if later syntax is unknown."""
    assert req.command
    reader = _PartReader(req, credential_scan=True)
    try:
        reader.read(req.command)
    except ValueError:
        reader.unread = True
        fallback = _PartReader(req, credential_scan=True)
        fallback.scan(req.command)
        reader.parts.extend(fallback.parts)
        reader.arrays += fallback.arrays
    return reader


def _git_storage_args(sub: str, args: list[str]) -> Iterator[str]:
    """Ignore message text, keeping message files and literal pathspecs."""
    for option, value in _git_message_args(sub, args):
        if value is None:
            yield option
        elif option != "--message" and not option.endswith("m"):
            yield value


def _chat_shell_part(req: Request, part: ShellPart, base: str, depth: int) -> bool:
    """Check file operands and redirections, parsing a shell's code in its own directory."""
    from brindle import chat_storage

    def protected(words: list[str], cwd: str) -> bool:
        return any(path and chat_storage.protected(_abs_path(path, cwd))
                   for word in words for path in _argument_paths(word))

    words = _wrapped_forms(part.words)[-1]
    operands = [*part.reads, *part.writes]
    if words:
        operands.extend(part.words[:len(part.words) - len(words) + 1])
        program, args = os.path.basename(words[0]), words[1:]
        if program in _SHELLS and (at := _shell_command_index(args)) is not None:
            def nested(text: str) -> bool:
                return depth >= 30 or _chat_shell(replace(req, cwd=base, command=text), depth + 1)

            if _check_shell_text(args[at], nested):
                return True
            args = [*args[:at], *args[at + 1:]]
        elif program in ("echo", "printf"):
            args = []
        elif program == "git":
            at, folders = _git_globals(args)
            if at < len(args) and args[at] in _GIT_MESSAGES:
                operands.extend(args[:at])
                files = list(_git_storage_args(args[at], args[at + 1:]))
                return protected(operands, base) or protected(files, os.path.join(base, *folders))
        operands.extend(args)
    return protected(operands, base)


def _chat_shell(req: Request, depth: int = 0) -> bool:
    from brindle import chat_storage

    if not req.command:
        return False
    if _names_paths_in_text(_slashed(req.command), chat_storage.denied_paths()):
        return True  # includes a path embedded in inline code
    for part in _storage_reader(req).parts:
        places = [part.cwd] if part.cwd else part.places or [req.cwd or req.worktree]
        if any(_chat_shell_part(req, part, base, depth) for base in places):
            return True
    return False


def chat_storage_denial(req: Request | None) -> Decision | None:
    """The raw storage boundary for provider hooks even with ordinary rules off,
    while Team chat is in use (chat_storage.in_use)."""
    from brindle import chat_storage

    if req is None:
        return None
    cwd = req.cwd or req.worktree
    denied = Decision("deny", "Team chat storage is protected. Use brindle's own tools instead: team_search and "
                              "team_read for chat, list_tasks for brindle's work")
    if req.path and (req.kind in PATH_KINDS or _team_chat_ask(req)) and pathkeys.placeable(req.path):
        if chat_storage.protected(_abs_path(req.path, cwd)):
            return denied
    if req.kind == "bash" and _chat_shell(req) and chat_storage.in_use():
        return denied
    return None


def prints_credentials(req: Request, depth: int = 0, *, plain: bool = False) -> bool:
    """A non-overridable output restriction, independent of grants and policy."""
    if req.kind != "bash" or not req.command or depth > 30:
        return False
    reader = _storage_reader(req)
    if any(_credential_words(req, part, part.words, depth, plain=plain) for part in reader.parts):
        return True
    # A path only the run resolves (pieces, $1, $(...), an array's pattern, a glob
    # dotglob lets select dot entries) that could be a store: what it reads can't be
    # told, so it may be one (``plain`` leaves these out, for decide's message).
    if not plain:
        if any(_part_reaches_store(part, part.dotglob) for part in reader.parts):
            return True
        # An array's list (f=(~/.ss?/id_*)), which only the scan reads, under dotglob as it was there.
        where = ShellPart([], "", req.cwd or req.worktree or None)
        if any(_word_reaches_store(where, word, dotglob) for words, dotglob in reader.arrays for word in words):
            return True
    # Does the command name a store anywhere: a part's words or redirections, an
    # assignment's value, a loop's list? Then a word or target only the run knows
    # may be that store ($f, "${a[0]}", $(...)): fail closed, unless every part is
    # a harmless check whose redirections resolve elsewhere. Without a store
    # named, an unresolved word is the policy's ordinary question.
    where = ShellPart([], "", req.cwd or req.worktree or None)
    named = (any(_touches_credentials(req, part, part.words) for part in reader.parts)
             or any(_credential_file(req, where, value) for value in reader.named))
    if reader.unread:    # text the splitter can't read is never resolved: what it names, it may touch
        return named or _names_store_in_text(req.command)
    return (named and any(part.unresolved for part in reader.parts)
            and not all(_harmless_check(req, part, part.words) for part in reader.parts))


@_push_read_scope()
def decide(req: Request | None, *, checks: list[str] | None = None,
           rules: list[Rule] | None = None, unmatched: str | None = None,
           session: str | None = None, saved: list[SavedAction] | None = None,
           spend: bool = False, groups: dict[str, dict] | None = None,
           preset_required: bool = False) -> Decision:
    """The policy's answer for ``req`` (see _decide), under a Team org's
    controls (permission_grants.org_decision), which come first: an org
    Block is final, and an org Ask stands over every allow (a rule's, the
    preset's, a capability group's) unless the member's own policy denies,
    settled only by a saved approval within the org's limits.
    ``preset_required``: the session was started under a session preset (a work
    request's); a deny when its entry is gone, and otherwise the one read of it
    answers the whole decision."""
    if req is None or req.kind not in KINDS:
        return Decision("ask", "brindle couldn't read the request")
    # PowerShell is checked as the shell command it maps to, in the call below.
    if req.tool != "PowerShell" and (denial := chat_storage_denial(req)):
        return denial
    if preset_required:
        found = session_preset(session)
        if found is None:
            return Decision("deny", PRESET_GONE)
        token = _pinned_preset.set({**(_pinned_preset.get() or {}), str(session): found})
        try:
            return decide(req, checks=checks, rules=rules, unmatched=unmatched, session=session, saved=saved,
                          spend=spend, groups=groups)
        finally:
            _pinned_preset.reset(token)
    context = dict(checks=checks, rules=rules, unmatched=unmatched, session=session, saved=saved, groups=groups)
    if req.tool == "PowerShell":
        return _decide_powershell(req, spend=spend, **context)
    if req.kind == "bash" and (windows_form := _backslash_paths_slashed(req.command)) != req.command:
        # On Windows an unquoted C:\Users\me\.ssh is two commands: bash drops each
        # backslash (C:Usersme.ssh), while a Windows tool, PowerShell or cmd reads the
        # path. Both readings are decided, then combined by _both_readings.
        other = _decide_as_written(replace(req, command=windows_form), spend=False, **context)
        found = _decide_as_written(req, spend=False, **context)
        final = _both_readings(found, other, _once_approval(req, saved, session))
        # A saved use is spent once, and only on what runs.
        if spend and final.decision == "allow" and final.saved and not spend_saved_use(final.saved):
            return Decision("ask", f"your saved action {final.saved} has no uses left; asking the user")
        return _name_push_destination(req, final)
    return _name_push_destination(req, _decide_as_written(req, spend=spend, **context))


def _name_push_destination(req: Request, answer: Decision) -> Decision:
    """A preset's branch ask, made only because a push left its branch out and
    brindle can't tell it, is the agent's to fix, not the person's to answer:
    deny it, saying how to name the branch. This never lets a push through:
    once named, the same rules decide it, so a protected branch still asks
    (also when the current branch is one: the rewritten push asks).
    A command that also names a protected branch, or pushes what can't be
    written that way (--all, --tags, a pattern), keeps its ask."""
    asks = [r for r in (answer.rule, *answer.asks) if r]
    if (answer.decision != "ask" or not answer.rule or answer.rule.id != "d-push-default"
            or any(r.source != "preset" or r.match_type != "push" and r.id != SHELL_SYNTAX_RULE for r in asks)):
        return answer
    pushes = pushes_in_repos(req, loose=True)
    unknown = [push for push, _ in pushes if push.destination == UNKNOWN_REF]
    if not unknown or not all(push.unnamed for push in unknown) or any(
            push_fits(r.match, push, repo, loose=True) for push, repo in pushes if push.destination != UNKNOWN_REF
            for r in asks if r.match_type == "push"):
        return answer
    return Decision("deny", "brindle can't tell which branch this pushes to. Name the remote and both branches "
                            "literally, for example `git push origin feat/x:feat/x` using your remote and branches.",
                    answer.rule)


def _both_readings(found: Decision, other: Decision, once: SavedAction | None) -> Decision:
    """The one answer for a command brindle reads two ways: ``found`` as
    written (bash's reading), ``other`` as a Windows program reads it
    (_backslash_paths_slashed). ``once``: the person's request-bound one-time
    approval of the command as written, if one is unspent (_once_approval).

        either reading denies               -> that deny (the Windows reading's first)
        else either reading asks, and
            ``once`` approves the command   -> allow, on ``once`` (decide spends its use)
            no ``once``                     -> that ask (the Windows reading's first)
        else (both allow)                   -> ``found``'s allow (on the saved action it used, if any)

    Only ``once`` crosses from one reading to the other: a lasting saved
    allow, a preset's or a rule's allow, and an org Ask settled within one
    reading answer for that reading alone."""
    for answer in (other, found):
        if answer.decision == "deny":
            return answer
    asking = next((answer for answer in (other, found) if answer.decision == "ask"), None)
    if asking is None:
        return found
    if once is not None:
        return Decision("allow", "the person approved this exact request once", asking.rule, saved=once.id)
    return asking


def _once_approval(req: Request, saved: list[SavedAction] | None, session: str | None) -> SavedAction | None:
    """The unspent request-bound one-time approval (save_once, Inbox's "once")
    of exactly ``req``, from ``saved`` (the store's when None)."""
    from brindle import permission_grants

    now = time.time()
    for action in load_store().saved if saved is None else saved:
        if (action.decision == "allow" and "request" in action.binding and action.uses_left is not None
                and action.uses_left > 0 and not action.expired(now)
                and (action.life != "session" or session and action.session == session)
                and permission_grants.covers(action, req, None)):
            return action
    return None


def _backslash_paths_slashed(command: str | None) -> str | None:
    """On Windows, ``command`` with each unquoted backslash bash would drop
    before a character a path name may hold (``C:\\Users``, ``.\\x``) made a
    forward slash, as a Windows program reads it; elsewhere, or with none,
    ``command`` itself. Inside quotes bash keeps the backslash already."""
    if not command or "\\" not in command or not pathkeys.windows():
        return command
    out, quote, i = [], "", 0
    while i < len(command):
        c = command[i]
        if quote == "'":
            quote = "" if c == "'" else quote
        elif c == "\\" and i + 1 < len(command):
            following = command[i + 1]
            out.append("/" + following if not quote and re.match(r"[\w.~-]", following) else c + following)
            i += 2
            continue
        elif c == "'" and not quote or c == '"':
            quote = "" if quote == c else c if not quote else quote
        out.append(c)
        i += 1
    return "".join(out)


def _decide_as_written(req: Request, *, checks: list[str] | None, rules: list[Rule] | None,
                       unmatched: str | None, session: str | None, saved: list[SavedAction] | None,
                       spend: bool, groups: dict[str, dict] | None) -> Decision:
    """decide for ``req``'s command as it is written. A device path no rule
    can be checked against (paths.placeable) is never allowed: what would
    allow it asks, while a deny (the member's or the org's) still stands.
    Likewise a command that sends a .env file over the network: only the
    person's one-time approval of this request allows it."""
    unplaceable = req.kind in PATH_KINDS and bool(req.path) and not pathkeys.placeable(req.path)
    upload = _sends_env_file(req)
    answer = _decide_written(req, checks=checks, rules=rules, unmatched=unmatched, session=session, saved=saved,
                             spend=spend and not unplaceable and not upload, groups=groups)
    if upload and answer.decision != "deny":
        rule = Rule("bash", req.command, "exact", "ask", "preset", id=ENV_UPLOAD_RULE, limits={"life": "once"},
                    person_only=True)
        once = _once_approval(req, saved, session)
        if once is None or spend and not spend_saved_use(once.id):
            return Decision("ask", "it sends a .env file over the network; asking the user", rule,
                            (rule, *answer.asks))
        return Decision("allow", "the person approved this exact request once", rule, saved=once.id)
    if unplaceable and answer.decision == "allow":
        return Decision("ask", "brindle can't tell which file this device path names, so no rule about it "
                               "can be checked; use a drive path (C:\\...)")
    return answer


def _decide_written(req: Request, *, checks: list[str] | None, rules: list[Rule] | None,
                    unmatched: str | None, session: str | None, saved: list[SavedAction] | None,
                    spend: bool, groups: dict[str, dict] | None) -> Decision:
    """_decide_as_written, before its device-path ask."""
    if prints_credentials(req):
        if not prints_credentials(req, plain=True):
            return Decision("deny", "can't tell which file this reads, and it could be a credential store; "
                                    "run it a simpler way")
        return Decision("deny", 'would print credentials; check a variable with [ -n "$VAR" ] '
                                'or print a non-secret one')
    if control_socket(req):
        return Decision("deny", CONTROL_SOCKET)
    from brindle import permission_grants

    rules = all_rules(req.repo_root or None) if rules is None else rules
    org = permission_grants.org_decision(req, rules, checks)
    if org is None:
        return _decide(req, checks=checks, rules=rules, unmatched=unmatched, session=session, saved=saved,
                       spend=spend, groups=groups)
    if org.decision == "deny":
        return org
    own = _decide(req, checks=checks, rules=rules, unmatched=unmatched, session=session, saved=[], spend=False,
                  groups=groups)
    if own.decision == "deny":
        return own
    if session_preset(session) is not None:
        # Under a session preset no saved action settles the org's Ask either: once, by the person.
        return own if own.decision == "ask" else _once_only(org)
    asks = tuple(dict.fromkeys([org.rule, *own.asks, *([own.rule] if own.decision == "ask" and own.rule else [])]))
    settled = permission_grants.settle(req, org.rule, load_store().saved if saved is None else saved,
                                       session=session, asks=asks, spend=spend)
    return settled or replace(org, reason=org.reason + "; asking the user", asks=asks)


def _decide_powershell(req: Request, *, spend: bool, **context) -> Decision:
    """decide for a command of Claude Code's PowerShell tool (Windows), as
    brindle.powershell reads it: the answer for the shell command that does the
    same, unless a rule about the cmdlet itself is stricter, or allows what the
    other leaves to the fallback. What can't be read is denied, whatever the
    preset, for the agent to write another way: no other check follows that
    knows PowerShell and brindle's rules."""
    from brindle import powershell

    reading = powershell.read(req.command)
    if reading is None:
        return Decision("deny", powershell.GUIDANCE)
    same = replace(req, tool="Bash", command=reading.mapped)
    if reading.verbatim == reading.mapped:
        return decide(same, spend=spend, **context)
    named = decide(replace(same, command=reading.verbatim), **context)
    if named.decision != "allow" and named.rule is not None and named.rule.id != SHELL_SYNTAX_RULE:
        if named.decision == "ask":     # the other form's deny is still final
            other = decide(same, **context)
            return other if other.decision == "deny" else named
        return named
    found = decide(same, spend=spend, **context)
    if found.decision == "ask" and found.rule is None and named.decision == "allow" and named.rule is not None:
        return named
    return found


def _decide(req: Request, *, checks: list[str] | None, rules: list[Rule], unmatched: str | None,
            session: str | None, saved: list[SavedAction] | None, spend: bool,
            groups: dict[str, dict] | None) -> Decision:
    """The policy's answer for ``req``: deny > ask > allow > the capability
    group's baseline (``groups``, brindle.permission_groups; the store's when
    None and ``unmatched`` is too) > ``unmatched`` (the store's setting when
    None). An ask a saved action covers (within
    every matching ask rule's limits; ``session``: the asking agent's
    session, for saved actions that last one) is settled by it. ``saved``:
    the saved actions to consider (the store's when None). ``spend``: the
    answer lets the call run, so a saved action with a use budget spends a use."""
    if req is None or req.kind not in KINDS:
        return Decision("ask", "brindle couldn't read the request")
    preset = session_preset(session)
    if preset is not None:
        # A session under a session preset (a restricted session): every caller passes its session.
        return _decide_session_preset(req, preset, checks=checks, rules=rules, session=session, saved=saved,
                                      spend=spend)
    store = None
    if rules is None or unmatched is None or saved is None:
        store = load_store()
    if rules is None:
        rules = all_rules(req.repo_root or None)
    if groups is None:
        groups = store.groups if unmatched is None else {}
    if unmatched is None:
        unmatched = store.unmatched
    if saved is None:
        saved = store.saved
    ruled = _rule_decision(req, rules, checks)
    if ruled is not None and ruled.decision == "deny":
        return ruled
    # A deny or ask on a part of the command, however it's spelled, beats an
    # allow of the whole; a read-only pipeline was already checked part by part.
    readonly = ruled is not None and ruled.rule is not None and ruled.rule.match_type == "readonly-pipeline"
    restricted = None if readonly else _restriction_in_parts(req, checks=checks, rules=rules)
    if restricted is not None and restricted.decision == "deny":
        return restricted
    if restricted is not None and (ruled is None or ruled.decision == "allow"):
        ruled = restricted
    if saved:
        from brindle import permission_grants

        # A saved deny stops it before any automatic allow; a saved allow is
        # weighed only once the policy's own answer is known (below).
        stopped = permission_grants.settle(req, None, saved, session=session, denies_only=True)
        if stopped is not None:
            return stopped
    if ruled is not None and ruled.decision == "allow":
        return ruled
    # Providers preapprove brindle's own server, including delegation and
    # workspace calls into attached repos. The generic MCP baseline must not
    # turn those calls back into prompts. The server enforces session repo
    # access and role restrictions; explicit ask/deny rules, saved denies and
    # org controls still take precedence. Match registered names exactly.
    if (ruled is None and req.kind == "mcp"
            and req.tool.startswith(("mcp__brindle__", "mcp_brindle_")) and req.tool in _brindle_tools()):
        return Decision("allow", "brindle's own MCP tool")
    from brindle import permission_groups

    # The parts of a command no rule covers: a capability group answers for
    # them even beside a part an ask rule covers (None: the whole command).
    open_parts = None
    argv = simple_argv(req.command) if req.kind == "bash" else None
    compound = req.kind == "bash" and req.command and (argv is None or _hands_code(argv))
    syntax = ruled is not None and ruled.rule is not None and ruled.rule.id == SHELL_SYNTAX_RULE
    # A command no rule covers as a whole, read part by part (read_parts), a cd's folder followed.
    unread: list[ValueError] = []
    read = read_parts(req, rules, checks, unread) if compound and (syntax or ruled is None) else None
    # What brindle can't verify, where it would ask anyway or (an eval of what only the run knows) wherever.
    unverified = compound and (syntax or ruled is None) and read is None
    # What the reader can't tell (it gave a reason) doesn't run for want of a rule: it may be what one covers.
    held = unverified and bool(unread)
    if unverified and ruled is None and any(isinstance(e, _Unverifiable) for e in unread):
        ruled = _syntax_ask(req)    # however this store answers what no rule covers
    if read is not None:
        answer = permission_groups.parts_decision(req, *read, groups, unmatched, rules, checks)
        if answer.decision != "ask":
            return answer
        answer = replace(answer, reason=answer.reason.removesuffix("; asking the user"))
        if answer.rule is None:
            if saved:
                from brindle import permission_grants

                settled = permission_grants.settle(req, None, saved, session=session, spend=spend)
                if settled is not None:
                    return settled
            return Decision("ask", answer.reason + "; asking the user")
        ruled = answer
    elif compound and (ruled is None or groups):
        parts = compound_parts(req.command)
        if parts:
            answers = [_part_decision(req, words, checks, rules) for words in parts]
            for answer in answers:
                if answer.decision == "deny":
                    return answer
            if ruled is None and not held and all(answer.decision == "allow" for answer in answers):
                return Decision("allow", "every part of the command is allowed by a rule")
            ruled = ruled or next((a for a in answers if a.decision == "ask" and a.rule is not None), None)
            open_parts = [words for words, answer in zip(parts, answers)
                          if answer.decision != "allow" and answer.rule is None]
    fallback, why = unmatched, "unmatched actions are denied" if unmatched == "deny" else "unmatched actions run"
    # An ask on one part of a command whose parts can't be read: the group answers for the whole.
    partial = (compound and open_parts is None and ruled is not None and read is None
               and (ruled.rule is None or not rule_matches(ruled.rule, req, checks)))
    if groups and (ruled is None or open_parts or partial):
        fallback, where = permission_groups.baseline(req, groups, rules, checks, open_parts)
        why = f"the {where} baseline is {fallback}"
        if ruled is not None and fallback == "deny":
            return Decision("deny", f"{ruled.reason}, but {why}", ruled.rule)
    if ruled is None and fallback == "deny":
        return Decision("deny", f"no rule covers it, and {why}")
    if ruled is None and fallback == "allow" and not held:
        # Nothing covers it, not even a part hiding in it (cd x && git push
        # origin main: _restriction_in_parts above): it runs.
        return Decision("allow", f"no rule covers it; {why}")
    if ruled is not None and ruled.decision == "ask":
        # Several ask rules may match (git push origin HEAD:main HEAD:release):
        # the strictest is the one shown, and a saved allow must fit every one.
        asks = tuple(dict.fromkeys([*(r for r in [ruled.rule] if r is not None), *_asks_in_force(req, rules, checks)]))
        # Shown: the strictest that surely applies (a push whose branch only git
        # knows may fit any push rule; nothing saved covers it anyway).
        sure = [r for r in asks if r.match_type != "push" or push_matches(r.match, req, loose=False)]
        strictest = min(sure, key=_ask_strictness) if sure else None
        if strictest is not None and strictest is not ruled.rule:
            ruled = Decision("ask", f"{VERBS['ask']} by {strictest.source} rule {strictest.id} "
                                    f"({strictest.describe()})", strictest)
        # A command brindle can't verify is approved once at a time, whatever else asks for it.
        if compound and not any(r.id == SHELL_SYNTAX_RULE for r in asks) and (
                unverified or read is None and read_parts(req, rules, checks) is None):
            asks += (_syntax_ask(req).rule,)
        ruled = replace(ruled, asks=asks)
    # What brindle can't verify that no rule asks for: an ask no rule made (a profile's
    # allowed_tools may still answer it), limited as the syntax ask is (once at a time).
    unruled = (_syntax_ask(req).rule,) if ruled is None and unverified else ()
    if saved:
        settled = permission_grants.settle(req, ruled.rule if ruled else None, saved, session=session,
                                           asks=ruled.asks if ruled else unruled, spend=spend)
        if settled is not None:
            return settled
    unchecked = permission_groups.unverifiable(groups, unmatched)
    # Unchecked: brindle can't verify it (the syntax ask is in force), alone or beside other asks.
    asks = ruled.asks if ruled else unruled
    syntax = any(r.id == SHELL_SYNTAX_RULE for r in (*asks, ruled.rule if ruled else None) if r)
    if syntax and unchecked == "deny":
        return Decision("deny", permission_groups.UNVERIFIABLE_GUIDANCE, ruled.rule if ruled else None)
    # The opt-in runs what brindle can't read; never what it could read but a deny rule may
    # cover a word of (read_parts: no reason in ``unread``), nor what another rule asks for.
    alone = ruled is None or ruled.rule is not None and ruled.rule.id == SHELL_SYNTAX_RULE and not asks[1:]
    if syntax and alone and unchecked == "allow" and unread and not any(isinstance(e, _DenyMayCover) for e in unread):
        return Decision("allow", f"brindle can't check it, and the {permission_groups.UNVERIFIABLE} setting runs "
                                 f"such commands", ruled.rule if ruled else None)
    if syntax:
        opaque_parts = _opaque_code_parts(req)
        opaque_answer = (permission_groups.parts_decision(req, opaque_parts, None, groups, unmatched, rules, checks)
                         if opaque_parts is not None else None)
        if opaque_answer is not None and opaque_answer.decision == "deny":
            return opaque_answer
        real_ask = any(r.id != SHELL_SYNTAX_RULE for r in asks)
        if opaque_answer is None or (opaque_answer.decision != "ask" and not real_ask):
            # A syntax ask is work for the agent, before any real approval can be
            # requested. Keep the marker internal until all parts and settings
            # have been checked, so readable commands retain their normal rules.
            return Decision("deny", SHELL_SYNTAX_GUIDANCE, ruled.rule if ruled else None, asks)
        # A readable part already needs the person's answer. Rewriting the
        # opaque input cannot remove that ask; all part and file denies won above.
    if ruled is not None:
        return Decision("ask", ruled.reason + "; asking the user", ruled.rule, ruled.asks)
    if req.kind == "bash" and req.command and simple_argv(req.command) is None:
        why = "the command isn't a single simple command, so no allow rule applies"
    elif req.kind == "read" and req.path:
        why = "not a file git tracks in the worktree, and no rule allows it"
    else:
        why = "no rule allows or denies it"
    return Decision("ask", f"{why}; asking the user", asks=unruled)


def decide_in_parts(req: Request, *, checks: list[str] | None = None,
                    rules: list[Rule], decisions: tuple[str, ...] = ("deny", "ask")) -> Decision | None:
    """The deny (or ask) for any simple command inside ``req``'s shell
    command (``cd x && rm y`` holds two), a deny first, else None: an exact
    or prefix rule on the whole command never sees a part of it."""
    found = _restriction_in_parts(req, checks=checks, rules=[rule for rule in rules if rule.decision in decisions])
    if found is None or found.decision not in decisions:
        return None
    return found if found.decision != "ask" else Decision("ask", found.reason + "; asking the user", found.rule)


def deny_in_parts(req: Request, *, checks: list[str] | None = None,
                  rules: list[Rule]) -> Decision | None:
    """The deny for any simple command inside ``req``'s shell command, else None."""
    return decide_in_parts(req, checks=checks, rules=rules, decisions=("deny",))


# -- restrictions inside a command ---------------------------------------------------------------
#
# A deny or ask rule must not be dodged by spelling: spacing, quotes, leading
# assignments, redirects, a substitution or a pattern the shell expands.
# _restriction_in_parts finds the deny or ask any part of a command is
# subject to; where the command's syntax can't be read and such a rule could
# match it, it answers the bound d-shell-syntax ask (_syntax_ask) rather than
# let it fall to an allow. It never makes an ask where no deny or ask rule
# is in force, and a read-only pipeline (readonly_pipeline) never reaches it
# as a whole.


def _restriction_parts(command: str, *, word_pattern: re.Pattern[str] = SIMPLE_COMMAND,
                       assigned: list[bool] | None = None,
                       redirects: list[tuple[str, str]] | None = None) -> list[list[str]] | None:
    """Command arguments without redirects, solely for restrictive matching.

    Unlike the allow parser, this accepts output files. With RESTRICTION_WORD
    it also accepts unquoted pathname patterns in arguments, for deciding
    whether a restriction could apply, not for literal matching. Quoted
    operators remain arguments; redirects and their operands are removed
    (into ``redirects``, as (operator, operand), when given), and so are
    leading assignments (``assigned`` gets whether each part had any).
    Unsupported syntax is unknown, never evidence that restrictions are absent.
    """
    from brindle.native.permissions import _SEPARATORS, _tokens

    # Keep literal substitution text inert here as in the allow reader;
    # Unclosed or actual substitutions remain unreadable; _tokens checks quotes.
    if _substitution_spans(command) != []:
        return None
    tokens = _tokens(command, word_pattern=word_pattern)
    if tokens is None:
        return None
    parts: list[list[str]] = []
    words: list[str] = []
    index = 0
    while index < len(tokens):
        operator, value = tokens[index]
        if not operator:
            words.append(value)
        elif value in _SEPARATORS:
            if words:
                parts.append(words)
                words = []
            elif value != "\n":
                return None
        elif value in (">", ">>", ">|", "<", "<>", ">&", "<&", "&>", "&>>"):
            index += 1
            if index >= len(tokens) or tokens[index][0]:
                return None
            if word_pattern is RESTRICTION_WORD and any(c in tokens[index][1] for c in "*?["):
                return None  # an expanded redirect can select a protected file
            if redirects is not None:
                redirects.append((value, tokens[index][1]))
        else:
            return None
        index += 1
    if words:
        parts.append(words)
    elif not parts or tokens[-1][1] in ("&&", "||", "|", "|&"):
        return None
    for words in parts:
        if assigned is not None:
            assigned.append(bool(words) and bool(re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*=.*", words[0])))
        while words and re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*=.*", words[0]):
            words.pop(0)
        if not words or words[0] in ("!", "{", "}", "if", "then", "else", "elif", "fi", "for", "while",
                                     "until", "do", "done", "case", "esac", "select", "function", "[[", "time", "coproc"):
            return None
        # A pattern in the executable position can select a different program.
        if word_pattern is RESTRICTION_WORD and any(c in words[0] for c in "*?["):
            return None
    return parts


# Programs whose reads a pattern's expansion is checked for (_globs_excluded).
READERS = ("grep", "rg", "head", "tail", "cat", "wc", "sed")
# Rules about what a command does, not the names it lists: plain ls can't match them.
_LISTING_SAFE = ("git-push", "git-force", "push", "rm-destructive")


def _expansion_spans(expansions: list[list[str]]) -> list[list[str]] | None:
    """Whole and per-file invocations of expanded words, bounded like snapshots.

    An extra glob match must not hide a restriction on an individual file.
    Keep the other operands when checking each name, including combinations
    of names from multiple patterns. None means the proof is too large.
    """
    choices = [[names, *([name] for name in names)] if len(names) > 1 else [names]
               for names in expansions]
    variants = list(itertools.islice(itertools.product(*choices), 501))
    if len(variants) > 500:
        return None
    return [[name for names in variant for name in names] for variant in variants]


def _globs_excluded(req: Request, parts: list[list[str]], rules: list[Rule],
                    path_denies: list[Rule], assigned: list[bool], redirects: list[tuple[str, str]]) -> bool:
    """Whether no restriction can apply to what the patterns in ``parts``
    expand to. Plain ``ls`` has a proof: listing names can't push, force
    a git action, rm or read a file's contents, so those rules (and the
    daemon-token deny) don't apply, nor do exact/prefix rules that don't
    overlap the words before its first pattern. A READERS program has one
    once its patterns are expanded, but releasing the command releases every
    part of it, so then every part must be ls, a read-only git command (no
    pattern reaches here) or a READERS program that only reads, whose
    expanded command no restriction matches and whose reads no deny covers,
    with no leading assignment or input redirect (a file it reads that no
    argument names). Any other program may treat an expanded name as a
    subcommand, option or file to act on."""
    readers = False
    # 2>/dev/null feeds a program nothing: only a redirect it reads from matters here.
    fed = any(op in ("<", "<>") or op == "<&" and not operand.isdigit() for op, operand in redirects)
    for words in parts:
        filters = _search_filters(words) if not any(assigned) and not fed else {}
        # An unmatched attached filter glob stays an option value. It cannot
        # add a file operand, so it needs no recursive-read proof here. If it
        # actually expands, keep the existing proof: its resulting text could
        # match a bash restriction even though it still names only a filter.
        first = next((i for i, word in enumerate(words) if any(c in word for c in "*?[")
                      and not (i in filters and word.startswith("--")
                               and _bounded_glob(word, req.cwd or req.worktree) == [])), None)
        if first is None:
            continue
        if words[0] in READERS or _git_search(req, words) is not None:
            readers = True
            continue
        removal = _plain_rm(words)
        if words[0] != "ls" and not removal:
            return False
        prefix = " ".join(" ".join(words[:first]).split()) + " "
        for rule in rules:
            token = rule.source == "preset" and rule.id == "d-daemon-sh"
            if token and removal and any(_may_name_token(req, word) for word in words[1:]):
                return False
            if rule.match_type in _LISTING_SAFE or token:
                continue
            if (rule.match_type in ("exact", "prefix")
                    and not prefix.startswith(rule.match) and not rule.match.startswith(prefix)):
                continue
            return False
    if not readers:
        return True
    if any(assigned):
        return False  # an assignment (LD_PRELOAD=..., a tool's config path) changes what any program does
    if fed:
        return False
    for words in parts:
        if words[0] == "ls" or words[0] == "git" and _readonly_git(req, words):
            continue
        if (words[0] not in READERS and _git_search(req, words) is None
                or not _readonly_part(req, words) or not _reads_clear(req, words, path_denies)):
            return False
        expanded = [_expanded(req, word) for word in words[1:]]
        if None in expanded:
            return False
        argv = [words[0], *(name for word, names in zip(words[1:], expanded) for name in (names[1:] or [word]))]
        # Expansion can narrow a filter or add operands; check the command
        # that will run as well as the literal spelling above.
        if not _readonly_part(req, argv) or not _reads_clear(req, argv, path_denies):
            return False
        spans = _expansion_spans([[words[0]], *(names[1:] or [word]
                                              for word, names in zip(words[1:], expanded))])
        if spans is None or _matching_restriction(
                [replace(req, command=" ".join(span)) for span in spans], None, rules, spans) is not None:
            return False
    return True


def _may_name_token(req: Request, word: str) -> bool:
    """Whether a pattern may select the daemon's token file (d-daemon-sh):
    its last piece matches the name, in a folder that may be the token's."""
    folder, _, name = word.rpartition("/")
    if not any(c in word for c in "*?[") or not fnmatch.fnmatchcase("daemon.json", name):
        return False
    if any(c in folder for c in "*?["):
        return True
    place = os.path.realpath(os.path.join(req.cwd or req.worktree or "", folder))
    return place == os.path.realpath(brindle_home()) or os.path.basename(place) == ".brindle"


# Matchers that must tell a word from its neighbours (an option from a message
# that mentions one), so they see the words quoted as written, not re-joined.
_WORD_MATCHERS = ("git-force", "git-push", "push", "rm-destructive")

# Wrappers that only run their arguments: per program, the options that take a
# value in the next word, the flags that take none, and the options with a value
# attached (a prefix), and how many operands come before the command.
# An option not listed here leaves the wrapper unrecognised.
_PLAIN_WRAPPERS: dict[str, tuple[frozenset[str], frozenset[str], tuple[str, ...], int]] = {
    "timeout": (frozenset({"-k", "--kill-after", "-s", "--signal"}),
                frozenset({"--foreground", "--preserve-status", "-v", "--verbose"}),
                ("--kill-after=", "--signal=", "-k", "-s"), 1),
    "nice": (frozenset({"-n", "--adjustment"}), frozenset(), ("--adjustment=", "-n"), 0),
    "nohup": (frozenset(), frozenset(), (), 0),
    "time": (frozenset({"-o", "-f"}), frozenset({"-p", "-l", "-h", "-v", "-a"}), (), 0),
    "env": (frozenset({"-u", "--unset", "-C", "--chdir"}), frozenset({"-i", "--ignore-environment", "-0"}),
            ("--unset=", "--chdir=", "-u"), 0),
    "stdbuf": (frozenset({"-i", "-o", "-e", "--input", "--output", "--error"}), frozenset(),
               ("--input=", "--output=", "--error=", "-i", "-o", "-e"), 0),
    "caffeinate": (frozenset({"-t", "-w"}), frozenset({"-d", "-i", "-m", "-s", "-u"}), (), 0),
    "command": (frozenset(), frozenset({"-p"}), (), 0),
    "exec": (frozenset({"-a"}), frozenset({"-c", "-l"}), (), 0),
    "sudo": (frozenset({"-a", "-C", "-D", "-g", "-h", "-p", "-R", "-r", "-t", "-T", "-U", "-u",
                        "--auth-type", "--close-from", "--chdir", "--group", "--host", "--prompt", "--chroot",
                        "--role", "--type", "--command-timeout", "--other-user", "--user"}),
             frozenset({"-A", "-b", "-B", "-E", "-H", "-i", "-k", "-n", "-N", "-P", "-S", "-s", "--askpass",
                        "--background", "--preserve-env", "--set-home", "--login", "--reset-timestamp",
                        "--non-interactive", "--no-update", "--bell", "--preserve-groups", "--stdin", "--shell"}),
             ("--auth-type=", "--close-from=", "--chdir=", "--group=", "--host=", "--prompt=", "--chroot=",
              "--role=", "--type=", "--command-timeout=", "--other-user=", "--user=", "--preserve-env=",
              "-a", "-C", "-D", "-g", "-h", "-p", "-R", "-r", "-t", "-T", "-U", "-u"), 0),
    "doas": (frozenset({"-u"}), frozenset({"-n"}), ("-u",), 0),
    "flock": (frozenset({"-w", "--wait", "-E", "--conflict-exit-code"}),
              frozenset({"-s", "--shared", "-x", "-e", "--exclusive", "-u", "--unlock", "-n", "--nonblock",
                         "-o", "--close", "-F", "--no-fork", "--verbose"}),
              ("-w", "--wait=", "-E", "--conflict-exit-code="), 1),
    "chroot": (frozenset({"--userspec", "--groups"}), frozenset({"--skip-chdir"}),
               ("--userspec=", "--groups="), 1),
    "unbuffer": (frozenset(), frozenset({"-p"}), (), 0),
}


# NAME= at the start of a word, whatever the value holds (a newline included).
_ASSIGNMENT = re.compile(r"[A-Za-z_][A-Za-z0-9_]*=")


def _unwrapped(words: list[str]) -> list[str] | None:
    """The command a plain wrapper (_PLAIN_WRAPPERS) runs, or None when ``words``
    isn't one, an option isn't known, or nothing is left to run."""
    if len(words) > 2 and os.path.basename(words[0]) == "brindle" and words[1] == "baseline":
        at = 2
        while at < len(words):
            if words[at] == "--base":
                at += 2
            elif words[at].startswith("--base="):
                at += 1
            else:
                break
        if words[at:at + 1] == ["--"]:
            at += 1
        return words[at:] or None
    spec = _PLAIN_WRAPPERS.get(os.path.basename(words[0])) if words else None
    if spec is None:
        return None
    valued, flags, attached, operands = spec
    program, i = os.path.basename(words[0]), 1
    while i < len(words):
        word = words[i]
        if word == "--":
            i += 1
            break
        if program == "env" and _ASSIGNMENT.match(word):
            i += 1
        elif program == "nice" and re.fullmatch(r"-\+?\d+", word):
            i += 1
        elif word in valued:
            i += 2
        elif word in flags or any(word.startswith(a) and len(word) > len(a) for a in attached):
            i += 1
        elif program in ("sudo", "doas") and re.match(r"-[A-Za-z]", word):
            for at, letter in enumerate(word[1:], 1):
                option = "-" + letter
                if option in valued:
                    i += at == len(word) - 1
                    break
                if option not in flags:
                    return None
            i += 1
        elif word.startswith("-") and len(word) > 1:
            return None
        else:
            break
    i += operands
    return words[i:] or None if i <= len(words) else None


def _wrapped_forms(words: list[str]) -> list[list[str]]:
    """``words`` and the command behind each plain wrapper around it, nested ones included."""
    forms = [words]
    while (inner := _unwrapped(forms[-1])) is not None:
        while inner and _ASSIGNMENT.match(inner[0]):
            inner = inner[1:]
        if not inner:
            break
        forms.append(inner)
    return forms


def _matching_restriction(parts: list[Request], checks: list[str] | None,
                          rules: list[Rule], words: list[list[str]] | None = None) -> Decision | None:
    """The first deny (else ask) in ``rules`` a part matches; with ``words``
    (each part's words), a _WORD_MATCHERS rule matches them shell-quoted."""
    quoted = [replace(part, command=shlex.join(w)) for part, w in zip(parts, words)] if words else parts
    behind: list[tuple[Request, Request]] = []    # what a plain wrapper runs: only a deny looks there
    for part, w in zip(parts, words or [part.command.split() for part in parts]):
        for inner in _wrapped_forms(w)[1:]:
            behind.append((replace(part, command=" ".join(inner)), replace(part, command=shlex.join(inner))))
    for wanted in ("deny", "ask"):
        for part, exact in [*zip(parts, quoted), *(behind if wanted == "deny" else [])]:
            for rule in rules:
                if rule.decision == wanted and rule_matches(
                        rule, exact if rule.match_type in _WORD_MATCHERS else part, checks):
                    return Decision(wanted, f"{VERBS[wanted]} by {rule.source} rule {rule.id} ({rule.describe()})",
                                    rule)
    return None


def _asks_in_force(req: Request, rules: list[Rule], checks: list[str] | None) -> list[Rule]:
    """Every ask rule that matches ``req`` as a whole or, for a shell
    command, any part of it (read as _restriction_in_parts reads it)."""
    parts = [req]
    if req.kind == "bash" and req.command:
        words = (_restriction_parts(req.command)
                 or _restriction_parts(req.command, word_pattern=RESTRICTION_WORD) or _segments(req.command))
        parts += [replace(req, command=" ".join(" ".join(w).split())) for w in words]
    return [r for r in rules if r.decision == "ask" and any(rule_matches(r, p, checks) for p in parts)]


def _ask_strictness(rule: Rule) -> tuple:
    """Sorts ask rules strictest first: by how long a saved approval may
    last (never, a time, the session, until revoked), then how wide."""
    limits = rule.limits or {}
    life = {"once": 0, "time": 1, "session": 2}.get(limits.get("life"), 3)
    scope = limits.get("max_scope")
    reach = LEVELS.index(scope) if scope in LEVELS else len(LEVELS) if not scope or scope in ("*", "**") else 0
    return life, limits.get("minutes") or 0, reach


# The whole command being checked while its substitutions are re-read alone
# (_restriction_in_parts, read_parts): whether HOME may change is judged on all of it.
_OUTERMOST: ContextVar[str | None] = ContextVar("brindle_outermost_command", default=None)


@contextmanager
def _whole_command_read(command: str) -> Iterator[None]:
    """Checks made inside read ``command`` as the whole command being
    checked, unless they already re-read part of an outer one."""
    token = _OUTERMOST.set(_OUTERMOST.get() or command)
    try:
        yield
    finally:
        _OUTERMOST.reset(token)


def _whole_command(check):
    """Runs ``check`` under _whole_command_read(its request's command)."""
    @functools.wraps(check)
    def wrapper(req: Request, *args, **kwargs):
        with _whole_command_read(req.command or ""):
            return check(req, *args, **kwargs)
    return wrapper


@_whole_command
def _restriction_in_parts(req: Request, *, checks: list[str] | None,
                          rules: list[Rule]) -> Decision | None:
    """The deny (else ask) that a part of ``req``'s shell command is subject
    to, the bound d-shell-syntax ask when its syntax can't be read and a deny
    or ask in force could match it, else None. Shell segments are never
    taken as allows."""
    if req.kind != "bash" or not req.command:
        return None
    # Unsupported syntax is not itself a restriction. Only an active Bash
    # restriction can require us to withhold an ordinary fallback.
    path_denies = [r for r in rules if r.kind == "read" and r.decision == "deny"]
    rules = [r for r in rules if r.kind == "bash" and r.decision in ("deny", "ask") and not r.expired()
             and (not r.repo_root or bool(req.repo_root) and os.path.realpath(req.repo_root) == r.repo_root)]
    if not rules:
        return None
    argv = simple_argv(req.command)
    if argv is not None and _hands_code(argv):    # bash -c x, as bash -c 'x' is: no allow rule stands in for reading it
        read = read_parts(req, rules, checks)
        return _syntax_ask(req) if read is None else read[1]
    flat = _flat_script(req.command, req.cwd or req.worktree)
    if flat is not None:
        if not flat.strip():
            return None    # only assignments of literals: nothing runs
        req = replace(req, command=flat)
    if "$(" in req.command or "`" in req.command:
        substituted = _substituted(req, checks, rules)
        if isinstance(substituted, Decision):
            return substituted
        req = substituted
    parsed = _restriction_parts(req.command)
    assigned: list[bool] = []
    redirects: list[tuple[str, str]] = []
    patterns = (_restriction_parts(req.command, word_pattern=RESTRICTION_WORD, assigned=assigned, redirects=redirects)
                if parsed is None else None)
    words = parsed if parsed is not None else patterns if patterns is not None else _segments(req.command)
    parts = [replace(req, command=" ".join(" ".join(part).split())) for part in words]
    matched = _matching_restriction(parts, checks, rules, words)
    if matched is not None:
        return matched
    if patterns is not None:
        uncertain = not _globs_excluded(req, patterns, rules, path_denies, assigned, redirects)
    else:
        uncertain = parsed is None and any(_may_restrict(rule, req.command) for rule in rules)
    return _syntax_ask(req) if uncertain else None


SHELL_SYNTAX_RULE = "d-shell-syntax"
SHELL_SYNTAX_GUIDANCE = ("brindle can't check this shell syntax. Split it into plain commands, name the files "
                         "instead of using a pattern, or avoid $(...) whose inner command writes; then try again.")


def _syntax_ask(req: Request) -> Decision:
    # A bound ask keeps unsupported shell syntax from falling to an allow
    # (the unmatched setting, a profile's allowed_tools or the CLI's own).
    # _decide returns an unresolved syntax ask to the agent as a deny with guidance.
    return Decision("ask", "shell syntax cannot be checked safely",
                    Rule("bash", req.command, "exact", "ask", "preset", id=SHELL_SYNTAX_RULE,
                         limits={"life": "once"}))


# Options whose value is only data, by (program, subcommand): the one place a
# $(...) or backtick substitution may supply a word without approval. Its
# inner commands are still checked.
SUBSTITUTION_DATA_OPTIONS: dict[tuple[str, str], tuple[str, ...]] = {
    ("git", "commit"): ("-m", "--message"),
    ("git", "tag"): ("-m", "--message"),
}
# Stands in for a substitution's output once its inner commands are checked.
_SUBSTITUTED = "BRINDLESUBSTITUTION"
_UNREADABLE = "BRINDLEUNREADABLE"    # a word prints_credentials' scan steps over


def _substituted(req: Request, checks: list[str] | None, rules: list[Rule]) -> Request | Decision:
    """``req`` with each top-level substitution replaced by a placeholder
    word, or the decision that ends the check. A substitution always runs its
    inner commands, so they get the whole restriction check (recursively,
    quoted or not); of a quoted heredoc fed to cat, only the cat is checked,
    as its body is data. Its output is unknown text, so it may only be the
    entire content of one double-quoted word (unquoted, the shell splits it
    into words) given to an option in SUBSTITUTION_DATA_OPTIONS, in a command
    with no leading assignments."""
    from brindle.native.permissions import _simple_commands

    spans = _substitution_spans(req.command)
    if spans is None:
        return _syntax_ask(req)
    for _, _, body, _ in spans:
        inner = _restriction_in_parts(replace(req, command="cat" if _heredoc_data(body) else body),
                                      checks=checks, rules=rules)
        if inner is not None:
            return inner
    pieces, last = [], 0
    for start, end, _, quoted in spans:
        if not (quoted and req.command[start - 1] == '"' and req.command[end:end + 1] == '"'):
            return _syntax_ask(req)
        pieces += [req.command[last:start], _SUBSTITUTED]
        last = end
    command = "".join(pieces) + req.command[last:]
    parsed = _simple_commands(command)
    if parsed is None:
        return _syntax_ask(req)
    for words, _ in parsed:
        for i, word in enumerate(words):
            if _SUBSTITUTED in word and not (
                    word == _SUBSTITUTED and i >= 3
                    and words[i - 1] in SUBSTITUTION_DATA_OPTIONS.get((words[0], words[1]), ())
                    and not any(_could_cover(rule, f"{words[0]} {words[1]}") for rule in rules)):
                return _syntax_ask(req)
    return replace(req, command=command)


def _could_cover(rule: Rule, head: str) -> bool:
    """Whether ``rule`` could match some command starting with ``head``,
    whatever a substituted message makes of the rest: unless its fixed
    leading text and ``head`` diverge, it might. A preset's rules are known
    not to apply to a commit or tag message."""
    if rule.source == "preset":
        return False
    if rule.match_type not in MATCH_TYPES:
        return True
    fixed = re.split(r"[*?\[]", rule.match, maxsplit=1)[0] if rule.match_type == "glob" else rule.match
    fixed = " ".join(fixed.split())
    return head.startswith(fixed) or fixed.startswith(head)


def _substitution_spans(command: str) -> list[tuple[int, int, str, bool]] | None:
    """(start, end, inner command, inside double quotes) of each outermost
    ``$(...)`` or backtick substitution, or None when one isn't closed."""
    spans, quote, i = [], "", 0
    while i < len(command):
        c = command[i]
        if c == "\\" and quote != "'":
            i += 2
            continue
        if quote == "'":
            quote = "" if c == "'" else quote
        elif c == "'" and not quote:
            quote = "'"
        elif c == '"':
            quote = "" if quote else '"'
        elif command.startswith("$(", i) or c == "`":
            end = _substitution_end(command, i)
            if end is None:
                return None
            spans.append((i, end, command[i + (1 if c == "`" else 2):end - 1], quote == '"'))
            i = end
            continue
        i += 1
    return spans


def _substitution_end(command: str, i: int) -> int | None:
    """The index just past the substitution starting at ``i``: a backtick
    ends at the next unescaped one; ``$(`` at its matching ``)``, skipping
    quotes, nested substitutions and heredoc bodies inside it."""
    if command[i] == "`":
        j = i + 1
        while j < len(command):
            if command[j] == "\\":
                j += 2
            elif command[j] == "`":
                return j + 1
            else:
                j += 1
        return None
    depth, j = 1, i + 2
    while j < len(command):
        c = command[j]
        heredoc = re.match(r"<<-?[ \t]*([\"']?)(\w+)\1", command[j:]) if c == "<" else None
        if c == "\\":
            j += 2
        elif c == "'":
            close = command.find("'", j + 1)
            if close < 0:
                return None
            j = close + 1
        elif c == '"':
            j += 1
            while j < len(command) and command[j] != '"':
                if command[j] == "\\":
                    j += 2
                elif command.startswith("$(", j) or command[j] == "`":
                    end = _substitution_end(command, j)
                    if end is None:
                        return None
                    j = end
                else:
                    j += 1
            if j >= len(command):
                return None
            j += 1
        elif command.startswith("$(", j) or c == "`":
            end = _substitution_end(command, j)
            if end is None:
                return None
            j = end
        elif heredoc is not None:
            close = re.compile(r"\n[ \t]*" + re.escape(heredoc.group(2)) + r"[ \t]*(?=\n|\)|$)")
            found = close.search(command, j + heredoc.end())
            if found is None:
                return None
            j = found.end()
        else:
            depth += {"(": 1, ")": -1}.get(c, 0)
            j += 1
            if depth == 0:
                return j
    return None


def _heredoc_data(body: str) -> bool:
    """Whether ``body`` only prints a quoted heredoc (``cat <<'EOF'``): its
    text is never expanded or run, and its first delimiter line is the last."""
    head, _, rest = body.strip(" \t\n").partition("\n")
    found = re.fullmatch(r"cat[ \t]+<<(-?)[ \t]*([\"'])(\w+)\2[ \t]*", head)
    if found is None:
        return False
    lines = rest.split("\n")
    strip = "\t" if found.group(1) else ""
    ends = [n for n, line in enumerate(lines) if line.lstrip(strip) == found.group(3)]
    return bool(ends) and ends[0] == len(lines) - 1


def _may_restrict(rule: Rule, command: str) -> bool:
    """Whether ``rule`` could match ``command`` once the shell expands it:
    the text the rule needs appears in the command, as written or with its
    quotes and escapes removed (``r''m -r\\f`` is ``rm -rf``). Expansions
    that assemble a word from pieces (``$'\\x72m'``, ``$X``, ``${X}``,
    ``{r,}m``) could produce any text, so they always could. A pathname
    pattern (``[p]ush``, ``--f*``) could be any word it matches; heredoc
    bodies are never expanded into names. Single-quoted text is never
    expanded either (``awk '{print $1}'``)."""
    if re.search(r"\$['\"{\w@*#?!$-]|\{[^}\s]*,", _unquoted(command)):
        return True
    # The shell deletes \<newline> before anything else: r\<newline>m is rm.
    text = command + "\n" + re.sub(r"[\"'\\]", "", command.replace("\\\n", ""))
    names = _HEREDOC.sub("\n", text)
    patterns = [w for w in re.split(r"[\s;&|()<>`]+", names) if any(c in w for c in "*?[")]

    def seen(word: str) -> bool:
        return word in text or any(fnmatch.fnmatchcase(word, p) for p in patterns)

    if rule.match_type in ("git-push", "push"):
        return seen("git") and seen("push")
    if rule.match_type == "git-force":
        return seen("git") and (any(_is_force(w.strip("`$(){};|&<>")) for w in text.split())
                                or any(seen(flag) for flag in ("-f", *FORCE_OPTIONS))
                                or seen("reset") and seen("--hard") or seen("branch") and seen("-D")
                                or seen("--delete") or seen("--discard-changes"))
    if rule.match_type == "rm-destructive":
        return (bool(re.search(r"(?<![\w.-])rm(?![\w.-])", text))
                or any(fnmatch.fnmatchcase("rm", p) for p in patterns))
    if rule.match_type not in MATCH_TYPES:
        return True
    literals = re.split(r"[*?\[\]]+", rule.match) if rule.match_type == "glob" else [rule.match]
    return all(seen(word) for literal in literals for word in literal.split())


def _unquoted(command: str) -> str:
    """``command`` with the text inside single quotes removed (the quotes
    stay, so ``$'...'`` still reads as an expansion). A single quote inside
    double quotes or after a backslash is literal and starts nothing."""
    out, quote, i = [], "", 0
    while i < len(command):
        c = command[i]
        if quote == "'":
            if c == "'":
                quote = ""
                out.append(c)
        elif c == "\\":
            out.append(command[i:i + 2])
            i += 1
        else:
            if c == "'" and not quote or c == '"':
                quote = "" if quote else c
            out.append(c)
        i += 1
    return "".join(out)


# -- scripts --------------------------------------------------------------------------------------
#
# An ordinary script (a for/while/if, variables set and used, a $(...)
# whose output is assigned, a quoted heredoc fed to a program) is read as
# the simple commands it runs (_flat_script), so a restriction is matched
# against each of them instead of answering the d-shell-syntax ask for the
# whole. A variable assigned a literal is substituted where the shell would
# expand it; one whose value only the run knows stays as written, which
# _restriction_in_parts reads as unknown, as before.

# The reserved words that open or continue a compound command before a command.
_SCRIPT_OPENERS = ("if", "then", "elif", "else", "do", "while", "until", "{")
# Reserved words and syntax _flat_script doesn't read: the script is checked as written.
_SCRIPT_UNREAD = ("case", "esac", "select", "function", "coproc")
_SCRIPT_OPERATORS = ("<<<", "<<-", "&>>", ";;", "&&", "||", "|&", ">>", "<<", ">&", "<&", "&>", ">|", "<>",
                     ";", "&", "|", "<", ">", "(", ")")
_SCRIPT_SEPARATORS = (";", "\n", "&&", "||", "|", "|&", "&")
# Builtins that may set a shell variable named among their arguments (read -r line, printf -v x).
_VARIABLE_SETTERS = frozenset({"read", "mapfile", "readarray", "getopts", "printf", "declare", "typeset", "local",
                               "export", "readonly", "let", "unset"})
# Programs that may run what a heredoc feeds them as commands (or wrap one that does):
# with one in the script, a heredoc body isn't data.
_STDIN_RUNNERS = frozenset({"sh", "bash", "zsh", "dash", "ksh", "fish", "xargs", "parallel", "source", ".", "eval",
                            "env", "sudo", "doas", "su", "exec", "command", "nohup", "nice", "time", "watch", "ssh",
                            "timeout"})
# The most simple commands a script may flatten to (loops unrolled).
_FLAT_LIMIT = 500
_REFERENCE = re.compile(r"\$(?:\{([A-Za-z_]\w*)\}|([A-Za-z_]\w*))")
_ASSIGNMENT = re.compile(r"([A-Za-z_]\w*)=")


# In any of a command's words (expansions resolved where they can be), what may set HOME even
# as an argument: a HOME word (HOME=x, read HOME, ${HOME:=x}), IFS (it changes how words
# split) or a ${...} beyond a plain reference (${x:=y}, ${!x}, ${a[x]}, whose subscript is
# arithmetic, which assigns what a value names: x='HOME=1').
_HOME_ANYWHERE = re.compile(r"\b(?:HOME|IFS)\b|\$\{")
# A word that may name the command that runs, and may then set HOME: a builtin that sets
# variables, runs text or makes a later word a setter (alias), "." (source), or a word with a
# pattern or brace (which may build such a name: {re,}ad, rea?, a[x]=1).
_HOME_SETTER_NAME = re.compile(
    r"(?:eval|source|trap|enable|wait|coproc|select|function|alias|shopt|\.|"
    + "|".join(sorted(_VARIABLE_SETTERS)) + r")|.*[\[*?{].*")
_SHELL_OPERATOR_CHARS = "();<>|&\n"
# Words that open or continue a compound command and are followed by a command: an assignment
# after one may not run. (function, coproc and select name something first: they are setters.)
_COMPOUND_WORDS = frozenset({"if", "then", "elif", "else", "fi", "while", "until", "do", "done", "for", "case",
                             "esac", "{", "}", "!"})
# A leading assignment (x=1, x+=1): the command comes after it.
_LEADING_ASSIGNMENT = re.compile(r"([A-Za-z_]\w*)(\+?)=")
# A word that only numbers a redirect's file descriptor (2>x, {fd}>x): the command comes after it.
_REDIRECT_FD = re.compile(r"\d+|\{[A-Za-z_]\w*\}")
# Stands in for the home in the resolved words: it names no setter, HOME or pattern.
_HOME_STAND_IN = "/brindlehome"
# Stands in for a substitution's output once its own commands are checked: a word only the run knows.
_RUN_ONLY = "$__brindle_run_only"
# After one of these, a later word may be the command that runs (command -p $c x, time -p x).
_NAMES_A_COMMAND = _STDIN_RUNNERS | {"command", "builtin", "stdbuf", "caffeinate", "flock", "unbuffer", "chroot"}


def _home_unchanged(command: str) -> bool:
    """Whether nothing in the command being checked (all of it, when
    ``command`` is a part of it re-read alone) may set HOME: then its $HOME
    is the home the run starts with."""
    return _home_kept((_OUTERMOST.get() or command).replace("\\\n", ""))


def _home_kept(command: str, variable: str = "HOME") -> bool:
    """Whether ``command`` leaves HOME (or PWD) free of explicit setters, read from its
    words as the shell sees them (quotes gone). A word that may name the
    command that runs (each simple command's first, or any after a wrapper
    such as command -p) must resolve to literal text: $HOME, or a variable a
    plain statement before it assigned a literal value. Else it may build a
    setter's name (c=a; re${c}d HOME). A literal command's arguments can't
    change this shell's HOME, so they may be only the run's (echo "$USER");
    each substitution's own commands are checked in turn. Then no word may
    name a setter (_HOME_SETTER_NAME), and none may change HOME as an
    argument (_HOME_ANYWHERE)."""
    if re.search(r"\(\(|\$\[", command):
        return False    # arithmetic: it assigns what a value names
    spans = _substitution_spans(command)
    if spans is None or not all(_home_kept(inner, variable) for _, _, inner, _ in spans):
        return False
    for start, end, _, _ in reversed(spans):
        command = command[:start] + _RUN_ONLY + command[end:]
    lexer = shlex.shlex(command, posix=True, punctuation_chars=_SHELL_OPERATOR_CHARS)
    lexer.whitespace = " \t\r"
    lexer.commenters = ""
    lexer.wordchars += "$`{}[]!@%^+,:#"
    try:
        tokens = list(lexer)
    except ValueError:
        return False
    known = {variable: _HOME_STAND_IN}
    definite = True    # every statement so far surely ran, in this shell
    words: list[str] = []
    assigned: list[tuple[str, str | None]] = []    # this command's leading assignments (value None: unknown)
    started = False    # whether this simple command has had its command word
    names = True    # whether the next word may name the command that runs
    wrapped = False    # after a wrapper, any later word of this command may
    redirect = loop_variable = False
    tokens.append(";")

    def operator(token: str) -> bool:
        return bool(token) and set(token) <= set(_SHELL_OPERATOR_CHARS)

    for index, token in enumerate(tokens):
        if operator(token):
            if ("<" in token or ">" in token) and not any(c in token for c in "()"):
                redirect = True    # its file is the next word; <(...) starts a command instead
                continue
            for name, value in assigned:
                # Alone, assignments set the shell's variables (surely, only on the plain path);
                # before a command, they may persist (a special builtin, posix mode).
                if value is not None and definite and not started:
                    known[name] = value
                else:
                    known.pop(name, None)
            assigned, started, names, wrapped = [], False, True, False
            definite = definite and set(token) <= set(";\n")
            continue
        resolved = re.sub(r"\$(?:\{([A-Za-z_]\w*)\}|([A-Za-z_]\w*))",
                          lambda found: known.get(found.group(1) or found.group(2), found.group(0)), token)
        unknown = "$" in resolved or "`" in resolved
        words.append(re.sub(r"\$\{([A-Za-z_]\w*)\}", r"$\1", resolved))    # ${x} is $x
        if redirect:
            redirect = False
            continue
        following = tokens[index + 1]
        if (_REDIRECT_FD.fullmatch(token) and operator(following) and ("<" in following or ">" in following)
                and not any(c in following for c in "()")):
            continue    # 2>/dev/null x: the number belongs to the redirect
        if loop_variable:
            loop_variable = False
            known.pop(token, None)    # for x in ...: the loop sets x
            continue
        if names and not started and not assigned and token in _COMPOUND_WORDS:
            definite = False
            loop_variable = token == "for"
            continue
        if names and not started and (found := _LEADING_ASSIGNMENT.match(token)):
            # x+=1 appends to a value; an unknown value leaves the variable unknown.
            value = None if found.group(2) or unknown else resolved[found.end():]
            assigned.append((found.group(1), value))
            continue
        started = True
        if names and (unknown or _HOME_SETTER_NAME.fullmatch(resolved)):
            return False    # the command that runs is only the run's, or may set HOME
        wrapped = wrapped or names and resolved in _NAMES_A_COMMAND | {"time"}
        names = wrapped
    anywhere = _HOME_ANYWHERE if variable == "HOME" else re.compile(r"\b(?:PWD|IFS)\b|\$\{")
    return not anywhere.search(" ".join(words))


@dataclass
class _Word:
    """A word as written, with the ``$NAME``/``${NAME}`` references in it
    (start, end, name, inside double quotes) and the ``$(...)``/backtick
    substitutions (their inner commands)."""
    raw: str
    spaced: bool
    refs: list[tuple[int, int, str, bool]]
    substitutions: list[str]

    def plain(self) -> str | None:
        """The word when it is literal text with nothing to expand or unquote."""
        return self.raw if re.fullmatch(r"[A-Za-z0-9_\-./:=@%+,{}!\[\]]+", self.raw) else None


def _backtick_inner(inner: str, quoted: bool) -> str:
    """A backtick substitution's inner command as its shell reads it: backticks
    remove the backslash before $, ` and \\ (and " inside double quotes)."""
    return re.sub(r'\\([$`\\"])' if quoted else r"\\([$`\\])", r"\1", inner)


def _parameter_word(command: str, start: int, quoted: bool) -> tuple[int, list, list] | None:
    """Read a ${...} for credential inspection without evaluating its operators."""
    base = re.match(r"\$\{([!#]?)([A-Za-z_]\w*)", command[start:])
    i = start + base.end() if base else start + 2
    refs, subs, quote = [], [], ""
    while i < len(command):
        char = command[i]
        if char == "\\":
            i += 2
        elif char == "'" and not quote and not quoted:    # inside "${...}" a ' is literal
            end = command.find("'", i + 1)
            if end < 0:
                return None
            i = end + 1
        elif char == '"':
            quote = "" if quote else char
            i += 1
        elif char == "}" and not quote:
            if base and base.group(1) != "#":
                refs.insert(0, (start, i + 1, base.group(2), quoted))
            return i + 1, refs, subs
        elif char == "`" or command.startswith("$(", i):
            end = _substitution_end(command, i)
            if end is None:
                return None
            inner = command[i + (1 if char == "`" else 2):end - 1]
            subs.append(_backtick_inner(inner, quoted or bool(quote)) if char == "`" else inner)
            i = end
        elif command.startswith("${", i):
            nested = _parameter_word(command, i, quoted or bool(quote))
            if nested is None:
                return None
            i, inner_refs, inner_subs = nested
            refs.extend(inner_refs)
            subs.extend(inner_subs)
        elif char == "$" and (found := _REFERENCE.match(command, i)):
            refs.append((i, found.end(), found.group(1) or found.group(2), quoted or bool(quote)))
            i = found.end()
        else:
            i += 1
    return None


_ANSI_C_ESCAPES = {"a": "\a", "b": "\b", "e": "\x1b", "E": "\x1b", "f": "\f", "n": "\n", "r": "\r",
                   "t": "\t", "v": "\v", "\\": "\\", "'": "'", '"': '"', "?": "?"}


def _ansi_c(body: str) -> str:
    """The text a ``$'...'`` body stands for, as bash decodes it (a NUL ends it)."""
    def one(found: re.Match) -> str:
        escape = found.group(0)[1:]
        if escape[0] in "01234567":
            return chr(int(escape, 8) & 0xFF)
        if escape[0] in "xuU":
            return chr(min(int(escape[1:], 16), 0x10FFFF)) if len(escape) > 1 else found.group(0)
        if escape[0] == "c":
            return chr(ord(escape[1].upper()) & 0x1F) if len(escape) > 1 else found.group(0)
        return _ANSI_C_ESCAPES.get(escape, found.group(0))
    text = re.sub(r"\\(?:[0-7]{1,3}|x[0-9a-fA-F]{0,2}|u[0-9a-fA-F]{0,4}|U[0-9a-fA-F]{0,8}|c.?|.)", one, body,
                  flags=re.S)
    return text.split("\0", 1)[0]


def _script_word(command: str, i: int, *, credential_scan: bool = False) -> tuple[str, list, list, int] | None:
    """The word starting at ``i``: (raw text, references, substitutions,
    end), or None for quoting or an expansion it doesn't read (``$'...'``,
    ``${x:-y}``) or an unclosed quote or substitution. A credential scan
    reads ``$'...'`` as the single-quoted text it decodes to, and a backtick
    substitution's inner command with the escape layer backticks remove."""
    start, refs, subs, quoted, n = i, [], [], False, len(command)
    pieces, copied, shift = [], i, 0    # credential_scan: $'...' rewritten as the '...' it stands for
    while i < n:
        c = command[i]
        if not quoted and (c in " \t\n" or c in ";&|<>()"):
            break
        if c == "\\":
            i += 2
        elif c == "'" and not quoted:
            close = command.find("'", i + 1)
            if close < 0:
                return None
            i = close + 1
        elif c == '"':
            quoted, i = not quoted, i + 1
        elif c == "`" or command.startswith("$(", i):
            end = _substitution_end(command, i)
            if end is None:
                return None
            inner = command[i + (1 if c == "`" else 2):end - 1]
            if c == "`" and "\\" in inner:
                if not credential_scan:
                    return None    # backticks remove an escape layer before the inner shell reads it
                inner = _backtick_inner(inner, quoted)
            subs.append(inner)
            i = end
        elif c == "$":
            found = _REFERENCE.match(command, i)
            if found:
                refs.append((i - start + shift, found.end() - start + shift, found.group(1) or found.group(2), quoted))
                i = found.end()
            elif credential_scan and command.startswith("${", i):
                parameter = _parameter_word(command, i, quoted)
                if parameter is None:
                    return None
                i, inner_refs, inner_subs = parameter
                refs.extend((s - start + shift, e - start + shift, name, q) for s, e, name, q in inner_refs)
                subs.extend(inner_subs)
            elif credential_scan and not quoted and command.startswith("$'", i):
                close = re.match(r"\$'((?:[^'\\]|\\.)*)'", command[i:], re.S)
                if close is None:
                    return None
                literal = "'" + _ansi_c(close.group(1)).replace("'", "'\\''") + "'"
                pieces += [command[copied:i], literal]
                shift += len(literal) - close.end()
                i += close.end()
                copied = i
            elif command.startswith("${", i) or not quoted and command.startswith("$'", i):
                return None
            else:
                i += 1    # $1, $@, $?: left as written, unknown
        else:
            i += 1
    if quoted:
        return None
    return "".join(pieces) + command[copied:i], refs, subs, i


def _script_tokens(command: str, *, credential_scan: bool = False,
                   partial: list[tuple] | None = None, code_input: bool = False) -> list[tuple] | None:
    """``("word", _Word)``, ``("op", text, spaced)`` and ``("heredoc", body,
    expands, spaced)`` for each word, operator and heredoc of ``command``,
    or None for what _flat_script doesn't read: a comment, a subshell,
    process substitution, ``;;`` or an unclosed heredoc. ``code_input`` reads
    input process substitutions only to classify an ask, never to allow it."""
    from brindle.native.permissions import _tokens

    out: list[tuple] = [] if partial is None else partial
    pending: list[tuple[str, bool, list]] = []   # heredocs whose body starts after the next newline
    i, n, spaced = 0, len(command), True
    while i < n:
        c = command[i]
        if c in " \t" or command.startswith("\\\n", i):
            i += 1 if c in " \t" else 2
            spaced = True
            continue
        if c == "\n":
            out.append(("op", "\n", spaced))
            i, spaced = i + 1, True
            for delimiter, dash, body in pending:
                while True:
                    if i >= n:
                        return None
                    end = command.find("\n", i)
                    end = n if end < 0 else end
                    line, i = command[i:end], end + 1
                    if (line.lstrip("\t") if dash else line) == delimiter:
                        break
                    body.append(line)
            pending = []
            continue
        if c == "#":
            if not credential_scan:
                return None
            end = command.find("\n", i)
            i = n if end < 0 else end
            continue
        if c in ";&|<>()":
            if code_input and command.startswith("<(", i):
                end = _substitution_end(command, i)
                if end is None or end < n and command[end] not in " \t\n;&|<>()":
                    return None
                out.append(("word", _Word(command[i:end], spaced, [], [command[i + 2:end - 1]])))
                i, spaced = end, False
                continue
            op = next(o for o in _SCRIPT_OPERATORS if command.startswith(o, i))
            if not credential_scan and (op in (";;", "(", ")")
                                        or op in ("<", ">") and command.startswith("(", i + 1)):
                return None
            i += len(op)
            if op in ("<<", "<<-"):
                while i < n and command[i] in " \t":
                    i += 1
                word = _script_word(command, i)
                delimiter = _tokens(word[0]) if word is not None and not word[1] and not word[2] else None
                if not delimiter or len(delimiter) != 1 or delimiter[0][0]:
                    return None
                raw, _, _, i = word
                body: list[str] = []
                pending.append((delimiter[0][1], op == "<<-", body))
                out.append(("heredoc", body, not any(q in raw for q in "'\"\\"), spaced))
            else:
                out.append(("op", op, spaced))
            spaced = False
            continue
        word = _script_word(command, i, credential_scan=credential_scan)
        if word is None and partial is not None and credential_scan:
            end = i + 1
            while end < n and command[end] not in " \t\n;&|<>()":
                end += 1
            word = (_UNREADABLE, [], [], end)
        if word is None:
            return None
        raw, refs, subs, i = word
        out.append(("word", _Word(raw, spaced, refs, subs)))
        spaced = False
    if pending:
        return None
    return out


def _script_items(tokens: list[tuple]) -> list[tuple]:
    """The script as ``("kw", word)`` (``("kw", word, piped)`` for a group's
    braces: a pipe before its { or after its }), ``("for", name, values or None)`` and
    ``("cmd", tokens, separator before, separator after, negated by !)``
    items. Raises ValueError for what _flat_script doesn't read."""
    commands: list[tuple[list, str, str]] = []
    current: list[tuple] = []
    before = ""
    after_subshell = False
    in_test = False    # inside [[ ... ]]: its && and || are the test's, and nothing they join runs
    for token in [*tokens, ("op", "", False)]:
        if in_test:
            if token[0] == "word":
                # A backslash-newline ends a word for bash but not here (]]\<newline> closes the test),
                # a second [[ can only be text once this test is open, and a ]] with quotes in it
                # (]\]) reads as nothing a person would mean: none of them is taken for a test.
                raw = token[1].raw
                if "\\\n" in raw or raw == "[[" or raw != "]]" and re.sub(r"[\"'\\]", "", raw) == "]]":
                    raise _Malformed("a [[ test it can't read")
                in_test = raw != "]]"
            elif token[0] != "op" or token[1] not in _TEST_OPERATORS:
                raise _Malformed("a [[ test left open")
            current.append(token)
            continue
        if (token[0] == "word" and token[1].raw == "[["
                and all(t[0] == "word" and t[1].plain() in (*_SCRIPT_OPENERS, "!") for t in current)):
            in_test = True
            current.append(token)
            continue
        if token[:2] == ("op", "("):
            if current:
                raise ValueError("a subshell after words")
            commands.append(([("word", _Word("{", True, [], []))], "|", ""))
            continue
        if token[:2] == ("op", ")"):
            if current:
                commands.append((current, before, ""))
            commands.append(([("word", _Word("}", True, [], []))], "", "|"))
            current, before = [], ""
            after_subshell = True
            continue
        if token[0] != "op" or token[1] not in (*_SCRIPT_SEPARATORS, ""):
            current.append(token)
        elif current:
            commands.append((current, before, token[1]))
            current, before = [], token[1]
        elif token[1] not in ("\n", "") and not after_subshell:
            raise ValueError("an empty command")
        after_subshell = False
    items: list[tuple] = []
    negated = False    # a ! before a { on a line of its own marks the group's first command
    for toks, before, after in commands:
        while toks and toks[0][0] == "word" and toks[0][1].plain() in (*_SCRIPT_OPENERS, "!"):
            if toks[0][1].raw != "!":    # a pipe into it: { runs in a subshell, and all of it reads the pipe
                items.append(("kw", toks[0][1].raw, before in ("|", "|&")))
            negated |= toks[0][1].raw == "!"
            toks = toks[1:]
        first = toks[0][1].plain() if toks and toks[0][0] == "word" else None
        if first == "for":
            words = [t[1] for t in toks]
            if len(words) < 2 or any(t[0] != "word" for t in toks) or not re.fullmatch(r"[A-Za-z_]\w*", words[1].raw):
                raise ValueError("a for loop it can't read")
            if len(words) > 2 and words[2].raw != "in":
                raise ValueError("a for loop it can't read")
            items.append(("for", words[1].raw, words[3:] if len(words) > 2 else None, before in ("|", "|&")))
            continue
        if first in ("done", "fi", "}"):
            # Piped, and given input in its redirections (done < file, } >out <<EOF): all of it reads that;
            # and whether it runs in a subshell of its own (piped on, or a background job).
            items.append(("kw", first, after in ("|", "|&"), any(_gives_input(token) for token in toks[1:]),
                          after in ("|", "|&", "&")))
            toks = toks[1:]
            if not toks:
                continue
            # The redirects of the whole loop (done < input): checked on a no-op command.
            if toks[0][0] == "word" and not (toks[0][1].raw.isdigit() and len(toks) > 1 and toks[1][0] != "word"):
                raise ValueError("words after " + first)
            toks = [("word", _Word(":", True, [], [])), *toks]
        elif first in _SCRIPT_UNREAD:
            raise ValueError(f"{first} isn't read")
        if toks:
            items.append(("cmd", toks, before, after, negated))
            negated = False
    return items


def _script_tree(items: list[tuple], i: int = 0, stops: tuple[str, ...] = ()) -> tuple[list[tuple], int]:
    """Nodes from ``items[i:]`` up to a reserved word in ``stops``:
    ``("cmd", ...)``, ``("for", name, values, body, fed, apart)``, ``("maybe",
    body, fed, apart)`` for what may run any number of times (if, while, until)
    and ``("group", body, piped, fed, apart)`` (piped: a pipeline's part, in a
    subshell of its own). ``fed``: a pipe runs into it, or its closing word's
    redirections give it input; ``apart``: it runs in a subshell of its own (a
    pipeline's part, ( ... ), a background job). Raises ValueError for a
    structure left open."""
    def expect(i: int, word: str) -> int:
        if i >= len(items) or items[i][:2] != ("kw", word):
            raise _Malformed(f"no {word}")
        return i + 1

    nodes: list[tuple] = []
    while i < len(items):
        item = items[i]
        if item[0] == "kw" and item[1] in stops:
            return nodes, i
        if item[0] == "cmd":
            nodes.append(item)
            i += 1
        elif item[0] == "for":
            body, i = _script_tree(items, expect(i + 1, "do"), ("done",))
            i = expect(i, "done")
            nodes.append(("for", item[1], item[2], body, item[3] or items[i - 1][3], item[3] or items[i - 1][4]))
        elif item[1] in ("while", "until"):
            cond, i = _script_tree(items, i + 1, ("do",))
            body, i = _script_tree(items, expect(i, "do"), ("done",))
            i = expect(i, "done")
            nodes.append(("maybe", cond + body, item[2] or items[i - 1][3], item[2] or items[i - 1][4]))
        elif item[1] == "if":
            body: list[tuple] = []
            while True:
                cond, i = _script_tree(items, i + 1, ("then",))
                branch, i = _script_tree(items, expect(i, "then"), ("elif", "else", "fi"))
                body += cond + branch
                if items[i][:2] != ("kw", "elif"):
                    break
            if items[i][:2] == ("kw", "else"):
                branch, i = _script_tree(items, i + 1, ("fi",))
                body += branch
            i = expect(i, "fi")
            nodes.append(("maybe", body, item[2] or items[i - 1][3], item[2] or items[i - 1][4]))
        elif item[1] == "{":
            body, i = _script_tree(items, i + 1, ("}",))
            i = expect(i, "}")
            nodes.append(("group", body, item[2] or items[i - 1][2], item[2] or items[i - 1][3],
                          item[2] or items[i - 1][4]))
        else:
            raise _Malformed(f"a stray {item[1]}")
    if stops:
        raise _Malformed(f"no {stops[-1]}")
    return nodes, i


def _assigned_in(nodes: list[tuple]) -> set[str] | None:
    """The variables ``nodes`` may set, or None when any may be (eval, source)."""
    names: set[str] = set()
    for node in nodes:
        if node[0] == "for":
            inner = _assigned_in(node[3])
            if inner is None:
                return None
            names |= inner | {node[1]}
        elif node[0] in ("maybe", "group"):
            inner = _assigned_in(node[1])
            if inner is None:
                return None
            names |= inner
        else:
            words = [t[1] for t in node[1] if t[0] == "word"]
            program = next((w.raw for w in words if not _ASSIGNMENT.match(w.raw)), None)
            if program in ("eval", "source", "."):
                return None
            names |= {m.group(1) for w in words if (m := _ASSIGNMENT.match(w.raw))}
            if program in _VARIABLE_SETTERS:
                names |= {m.group(0) for w in words if (m := re.match(r"[A-Za-z_]\w*", w.raw))}
    return names


def _runner_name(word: str) -> str:
    """A program's name as the lists of runners have it: python3.12 is python3."""
    return re.sub(r"^(python3?|ruby|node|perl|php|lua)[\d.]+$", r"\1", os.path.basename(word))


def _hands_code(words: list[str]) -> bool:
    """Whether a simple command's words run as a shell's code: bash -c x has no
    quotes, but x is a command as much as in bash -c 'x'."""
    names = [_runner_name(word) for word in words]
    return names[0] in _SHELLS or names[0] in ("eval", "trap") or (
        names[0] in _TOOL_RUNNERS - _RUNS_ITS_INPUT and any(name in _SHELLS for name in names))


def _heredoc_readers(tokens: list[tuple]) -> set[str]:
    """Each program that may read a heredoc or here-string in ``tokens``: the
    words of its own pipeline, or anywhere in the script when it feeds a
    compound command (done <<EOF, } <<EOF), whose every part inherits it. Its
    text is the input, never a program; and ``.`` is only source where a
    command starts (git add . names a folder)."""
    groups: list[list[tuple]] = [[]]
    for token in tokens:
        if token[0] == "op" and token[1] in (";", "\n", "&&", "||", "&"):
            groups.append([])
        else:
            groups[-1].append(token)
    readers: set[str] = set()
    for group in groups:
        if not any(t[0] == "heredoc" or t[:2] == ("op", "<<<") for t in group):
            continue
        if group[0][0] != "word" or group[0][1].raw in ("done", "fi", "}", "esac"):
            group = tokens
        readers |= {_runner_name(t[1].raw.strip("\"'")) for t in group if t[0] == "word"} - _SOURCES
        readers |= _SOURCES & {t[1].raw for t, before in zip(group, [("op", ";", False), *group])
                               if t[0] == "word" and before[0] == "op" and before[1] in _SCRIPT_SEPARATORS}
    return readers


def _gives_input(token: tuple) -> bool:
    """Whether a token gives a command something to read: a heredoc, a here-string or a file."""
    return token[0] == "heredoc" or token[0] == "op" and token[1] in ("<", "<<<", "<>", "<&")


def _dq_escaped(text: str) -> str:
    return re.sub(r'([\\"$`])', r"\\\1", text)


class _Flattener:
    """Walks a script's nodes (_script_tree) in order, keeping the literal
    value each variable surely has (``("lit", text)``, or ``("glob",
    pattern)`` for a for loop's pattern word), and collects the simple
    commands it runs."""

    def __init__(self, cwd: str, *, credential_scan: bool = False, reading: bool = False,
                 snapshot_loops: bool = False, code_input: bool = False):
        self.cwd = cwd
        self.credential_scan = credential_scan
        self.snapshot_loops = snapshot_loops
        self.code_input = code_input
        self.runners = _CODE_RUNNERS if reading else _STDIN_RUNNERS    # _PartReader's: any program that runs a heredoc
        self.reading = reading
        self.out: list[str] = []
        # Whether each runs in this shell whenever the script does (not in an if, a loop,
        # after && or ||, in a pipeline, or a substitution's subshell).
        self.definite: list[bool] = []
        # Whether each runs only if the command before it succeeded (after && or in its
        # pipeline), and whether what follows it runs only if it succeeded, in this shell
        # (before &&, not negated or at a pipeline's end): what a cd's chain is (_PartReader).
        # Neither in an if, a loop or a substitution, nor anywhere after a negation (! { ... }).
        self.chained: list[tuple[bool, bool]] = []
        self.fed: list[bool] = []    # whether each reads a pipe or a loop's input (a program may run it)
        self.track = True
        self.changed = False
        # A credential scan's record of what assignments and for-loop lists resolve to:
        # paths a part never sees as a word (f=~/.ssh; for f in "$HOME"/.ssh/*).
        self.named: list[str] = []
        # The subshell each runs in, as the path of subshells from the script's own shell (()
        # for that shell): what a shopt changes lasts only in its own (_PartReader.options).
        self.scopes: list[tuple] = []
        self.scope: tuple = ()
        self.ids = itertools.count()
        self.loop: tuple = ()    # enclosing for loops; -1 marks an unbounded conditional/loop body
        self.loops: list[tuple] = []

    def emit(self, command: str, definite: bool = False, chained: tuple[bool, bool] = (False, False),
             fed: bool = False, scope: tuple | None = None, loop: tuple | None = None) -> None:
        self.out.append(command)
        self.definite.append(definite)
        self.chained.append(chained if self.track else (False, False))
        self.fed.append(fed)
        self.scopes.append(self.scope if scope is None else scope)
        self.loops.append(self.loop if loop is None else loop)
        if len(self.out) > _FLAT_LIMIT:
            raise ValueError("too many commands")

    def script(self, command: str, env: dict, top: bool = True) -> None:
        tokens = _script_tokens(command, credential_scan=self.credential_scan, code_input=self.code_input)
        if tokens is None:
            raise ValueError("unreadable syntax")
        if _heredoc_readers(tokens) & self.runners:
            raise ValueError("a heredoc may be run as commands")
        nodes, _ = _script_tree(_script_items(tokens))
        if self.credential_scan:
            # The shell's $HOME is known before the run: a credential scan resolves it (and ~) to the
            # real home in every word, so "$HOME"/.aws or d="$HOME"; cat "$d/.npmrc" names the store.
            env.setdefault("HOME", ("lit", _shell_home()))
        elif top and _home_unchanged(command):
            # Otherwise only at the top of a command that can't change HOME anywhere, its
            # substitutions included, so W=$HOME/x; git -C $W status names a real path.
            env.setdefault("HOME", ("lit", _shell_home()))
        self.walk(nodes, env, True)

    def walk(self, nodes: list[tuple], env: dict, definite: bool, chains: bool = True, fed: bool = False) -> None:
        success_env = None
        for node in nodes:
            if node[0] == "cmd":
                on_success = (definite and chains and self.track and not node[4] and node[2] == "&&"
                              and node[3] in ("", ";", "\n", "&&"))
                if on_success:
                    if success_env is None:
                        success_env = dict(env)
                    words = [t[1] for t in node[1] if t[0] == "word"]
                    head = next((w for w in words if not _ASSIGNMENT.match(w.raw)), None)
                    mutates = any(_REFERENCE.fullmatch(w.raw[start:end]) is None
                                  for w in words for start, end, _, _ in w.refs)
                    mutates |= any(w.raw.startswith("{") and _REDIRECT_FD.fullmatch(w.raw) for w in words)
                    if mutates or head is not None and (head.plain() is None
                            or head.raw in _VARIABLE_SETTERS | _WRAPPERS | {"trap"}
                            or words and _LEADING_ASSIGNMENT.match(words[0].raw)):
                        # A setter may name its target indirectly, and a special
                        # builtin may retain leading environment assignments.
                        # Track only plain assignments and ordinary commands.
                        success_env.clear()
                        env.clear()
                else:
                    success_env = None
                self.track &= not node[4]
                chained = (chains and node[2] in ("&&", "|", "|&"),
                           chains and node[2] in ("", ";", "\n", "&&", "&") and node[3] == "&&")
                # A pipeline's part or a background job runs in a subshell of its own.
                kept = self.scope
                if node[2] in ("|", "|&") or node[3] in ("|", "|&", "&"):
                    self.scope = kept + (next(self.ids),)
                self.command(node[1], success_env if on_success else env, definite and node[2] in ("", ";", "\n")
                             and node[3] in ("", ";", "\n", "&&", "||"), chained, fed or node[2] in ("|", "|&"),
                             known_assignments=on_success)
                if on_success:
                    # These values hold only if every preceding && succeeded.
                    # Outside that chain, even a previously known value may have changed.
                    assigned = _assigned_in([node])
                    if assigned is None:
                        env.clear()
                    for name in assigned or ():
                        env.pop(name, None)
                self.scope = kept
                continue
            success_env = None
            self.changed = True
            kept = self.scope
            if node[-1]:    # ( ... ), a piped or backgrounded group, loop or if: a subshell of its own
                self.scope = kept + (next(self.ids),)
            self.compound(node, env, chains, fed)
            self.scope = kept

    def compound(self, node: tuple, env: dict, chains: bool, fed: bool) -> None:
        """A group, loop or if (_script_tree's nodes), walked in the current scope."""
        if node[0] == "group":
            # Not definite: it may be skipped (false && { ... }), backgrounded or in a subshell (piped),
            # so what it assigns isn't known afterwards.
            self.walk(node[1], env, False, chains and not node[2], fed or node[3])
            return
        fed_in = fed or node[-2]
        body = node[3] if node[0] == "for" else node[1]
        values = self.loop_values(node[2], env) if node[0] == "for" else []
        assigned = _assigned_in(body)
        if assigned is None:
            env.clear()
        for name in assigned or ():
            env.pop(name, None)    # a later pass sees what an earlier one set
        kept = self.loop
        if node[0] == "maybe":
            self.loop += (-1,)
            self.walk(body, env, False, False, fed_in)
            self.loop = kept
            return
        self.loop += (next(self.ids),) if all(value is not None for value in values) else (-1,)
        for value in dict.fromkeys(values):
            if value is None:
                env.pop(node[1], None)
            else:
                env[node[1]] = value
            self.walk(body, env, False, False, fed_in)
        self.loop = kept
        env.pop(node[1], None)

    def loop_values(self, words: list[_Word] | None, env: dict) -> list[tuple | None]:
        """What a for loop's variable takes, in order (None: unknown)."""
        from brindle.native.permissions import _tokens

        if words is None:
            return [None]    # for x; do: the positional parameters
        values: list[tuple | None] = []
        for word in words:
            for inner in word.substitutions:
                self.substitution(inner, env)
            text = self.resolved(self.text(word, env))
            if self.credential_scan:
                self.named.append(text)
            if word.substitutions:
                return [None]
            found = _tokens(text, word_pattern=SIMPLE_COMMAND)
            if found is not None and not any(is_op for is_op, _ in found):
                values += [("lit", value) for _, value in found]
            elif RESTRICTION_WORD.fullmatch(text) and " " not in text:
                if self.snapshot_loops:
                    names = _bounded_glob(text, self.cwd) if self.cwd and "**" not in text else None
                    if not names or len(values) + len(names) > _FLAT_LIMIT:
                        raise ValueError("a loop list without bounded literal matches")
                    values += [("lit", name) for name in names]
                else:
                    values.append(("glob", text))
            else:
                return [None]
        return values

    def substitution(self, inner: str, env: dict) -> None:
        sub = _Flattener(self.cwd, credential_scan=self.credential_scan, reading=self.reading,
                         snapshot_loops=self.snapshot_loops, code_input=self.code_input)
        sub.ids, sub.scope = self.ids, self.scope + (next(self.ids),)    # a subshell of its own
        sub.loop = self.loop
        sub.script(inner, dict(env), top=False)    # what HOME is here is what the outer script left
        for command, fed, scope, loop in zip(sub.out, sub.fed, sub.scopes, sub.loops):
            self.emit(command, fed=fed, scope=scope, loop=loop)
        self.named += sub.named

    def resolved(self, text: str) -> str:
        """A credential scan's reading of an assignment value or loop word
        once known variables are in: an unquoted leading ~ is the home (the
        shell expands it there), and one quoted piece is unquoted."""
        if not self.credential_scan:
            return text
        if re.match(r"~(?=/|$)", text):
            text = _shell_home() + text[1:]
        if any(c in text for c in "\"'"):
            try:
                pieces = shlex.split(text)
            except ValueError:
                return text
            if len(pieces) == 1:
                text = pieces[0]
        return text

    def text(self, word: _Word, env: dict, assignment: bool = False) -> str:
        """``word`` as written with each reference to a known variable
        replaced by text the shell reads as the same words; any other stays."""
        out, last = [], 0
        for start, end, name, quoted in word.refs:
            if _REFERENCE.fullmatch(word.raw[start:end]) is None:
                continue    # a parameter operator isn't a plain variable substitution
            value = env.get(name)
            replacement = None
            if value is not None and value[0] == "glob":
                # A loop over a pattern: each name it matches, as one word ("$f") or split again ($f).
                whole = word.raw == word.raw[start:end] or quoted and word.raw == f'"{word.raw[start:end]}"'
                names = _bounded_glob(value[1], self.cwd or None) if whole and not assignment and not quoted else None
                if whole and not assignment and (quoted or names is not None and not any(
                        re.search(r"[\s*?\[]", match) for match in names)):
                    self.changed = True
                    return value[1]
            elif value is not None:
                text = value[1]
                fields = [f for f in re.split(r"[ \t\n]+", text) if f]
                if quoted:
                    replacement = _dq_escaped(text)
                elif assignment:
                    replacement = f'"{_dq_escaped(text)}"'
                elif not any(c in text for c in "*?["):
                    replacement = " ".join(shlex.quote(f) for f in fields)
                elif all(RESTRICTION_WORD.fullmatch(f) for f in fields):
                    replacement = " ".join(fields)    # it expands to the names the pattern matches
            if replacement is not None:
                out += [word.raw[last:start], replacement]
                last = end
                self.changed = True
        return "".join(out) + word.raw[last:]

    def heredoc(self, body: list[str], env: dict) -> None:
        """What an expanding heredoc runs and prints: each substitution as what
        it runs, each variable as printing it. Its quotes are only text."""
        def printed(name: str) -> None:
            word = f"${{{name}}}"
            self.emit(f"echo {self.text(_Word(word, True, [(0, len(word), name, False)], []), env)}")

        text, i = "\n".join(body), 0
        while i < len(text):
            c = text[i]
            if c == "\\":
                i += 2
            elif c == "`" or text.startswith("$(", i):
                end = _substitution_end(text, i)
                if end is None:
                    raise ValueError("a heredoc that expands in a way it can't read")
                inner = text[i + (1 if c == "`" else 2):end - 1]
                self.substitution(_backtick_inner(inner, True) if c == "`" else inner, env)
                i = end
            elif text.startswith("${", i):
                found = _parameter_word(text, i, True)
                if found is None:
                    raise ValueError("a heredoc that expands in a way it can't read")
                i, refs, subs = found
                for inner in subs:
                    self.substitution(inner, env)
                for ref in refs:
                    printed(ref[2])
            elif c == "$" and (found := _REFERENCE.match(text, i)):
                printed(found.group(1) or found.group(2))
                i = found.end()
            else:
                i += 1

    def command(self, tokens: list[tuple], env: dict, definite: bool,
                chained: tuple[bool, bool] = (False, False), fed: bool = False,
                *, known_assignments: bool = False) -> None:
        from brindle.native.permissions import _tokens

        words = [t[1] for t in tokens if t[0] == "word"]
        # export D=/path sets its variables as an assignment does; the export still runs as a
        # command of its own (what it exports reaches every program after it).
        exported = (len(words) == len(tokens) > 1 and words[0].raw == "export"
                    and all(_ASSIGNMENT.match(w.raw) for w in words[1:]))
        # Plain assignments expand left to right, each seeing the one before; export's
        # words all expand before any of its assignments is made.
        seen = dict(env) if exported else env
        if exported or len(words) == len(tokens) and all(_ASSIGNMENT.match(w.raw) for w in words):
            self.changed = True
            for word in words[exported:]:
                name = _ASSIGNMENT.match(word.raw).group(1)
                if name == "CDPATH":
                    raise _Unverifiable("CDPATH changes where a cd leads")
                if _PROGRAM_VARIABLES.fullmatch(f"{name}="):
                    raise ValueError(f"{name} changes which program runs or how words split")
                for inner in word.substitutions:
                    self.substitution(inner, seen)
                value = self.text(word, seen, assignment=True)[len(name) + 1:]
                home = seen.get("HOME")
                if re.match(r"~(?=/|$)", value) and home is not None and home[0] == "lit":
                    # An unquoted leading ~ is the home, expanded once as the value is assigned
                    # (W=~/x); a quoted one, ~user or another ~ in it stays unknown.
                    value = f'"{_dq_escaped(home[1])}"{value[1:]}'
                    self.changed = True
                text = self.resolved(value)
                if self.credential_scan:
                    self.named.append(text)
                # Read as written: its quotes make one value of x="gh auth token".
                found = _tokens(value) if value else [(False, "")]
                known = ((definite or known_assignments) and not word.substitutions and "~" not in text and found is not None
                         and len(found) == 1 and not found[0][0])
                if known:
                    env[name] = ("lit", found[0][1])
                else:
                    env.pop(name, None)
            if not exported:
                return
        program = next((w.raw for w in words if not _ASSIGNMENT.match(w.raw)), None)
        if program in ("eval", "source", "."):
            env.clear()
        elif program in _VARIABLE_SETTERS and not exported:
            for word in words:
                if found := re.match(r"[A-Za-z_]\w*", word.raw):
                    env.pop(found.group(0), None)
        pieces: list[str] = []
        for index, token in enumerate(tokens):
            if token[0] == "heredoc":
                _, body, expands, spaced = token
                if index and tokens[index - 1][0] == "word" and tokens[index - 1][1].raw.isdigit() and not spaced:
                    raise ValueError("a heredoc on another descriptor")
                if expands:
                    self.heredoc(body, seen)
                self.changed = True    # its body is only the program's input
                continue
            spaced, text = (token[1].spaced, self.text(token[1], seen)) if token[0] == "word" else (token[2], token[1])
            pieces.append((" " if spaced and pieces else "") + text)
        if pieces:
            # Its own input goes with the command that's resolved (S=sh; $S <<<x): the raw words can't tell.
            self.emit("".join(pieces), definite, chained, fed or any(_gives_input(token) for token in tokens))


def _flat_script(command: str, cwd: str) -> str | None:
    """The simple commands ``command`` runs, one per line, with loops
    unrolled, known variables substituted, the inner commands of an
    assigned ``$(...)`` in place of the assignment, and quoted heredoc
    bodies dropped (they are a program's input, unless a shell may read
    them). None when there's nothing to flatten or its syntax isn't read."""
    flattener = _Flattener(cwd)
    try:
        flattener.script(command, {})
    except ValueError:
        return None
    return "\n".join(flattener.out) if flattener.changed else None


# -- reading a command part by part -------------------------------------------------------------
#
# A command no simpler reading covers (a pattern, a tilde, a variable, a
# redirection, a loop) is read as the simple commands it runs (ShellPart),
# each judged on its own (read_parts; brindle.permission_groups decides the
# whole from them). What can't be verified gives None: a dynamic eval or
# source, a heredoc a program may run as code, a program only the run knows,
# or a word only the run knows where a deny rule could match it.

# Programs that run what they're fed as code: a heredoc or here-string to one isn't data.
_INTERPRETERS = frozenset({"python", "python3", "node", "ruby", "perl", "php", "osascript", "deno", "bun", "lua",
                           "Rscript", "irb", "swift"})
# Fed text, these run its lines: sqlite3's .shell, ed's !, a debugger's commands.
_COMMAND_READERS = frozenset({"sqlite3", "psql", "mysql", "ed", "ex", "gdb", "lldb"})
_CODE_RUNNERS = _STDIN_RUNNERS | _INTERPRETERS | _COMMAND_READERS
# Programs that run another program named among their arguments.
_WRAPPERS = _STDIN_RUNNERS | {"builtin", "stdbuf", "caffeinate", "flock", "unbuffer", "chroot"}
# ... and that run a project's own tool the same way (uv run python).
_TOOL_RUNNERS = _WRAPPERS | {"uv", "poetry", "pipenv", "pdm", "hatch", "rye", "conda", "bundle", "npx", "brindle"}
_SHELLS = frozenset({"sh", "bash", "zsh", "dash", "ksh", "fish"})
# Fed a heredoc, these run its lines as commands: brindle doesn't take that for data, whatever
# the store answers for what no rule covers. (The other _STDIN_RUNNERS only pass it on.)
_SOURCES = frozenset({"source", ".", "eval"})
_RUNS_ITS_INPUT = _SHELLS | _SOURCES | {"xargs", "parallel", "ssh", "at", "batch"}
# The options by which an interpreter is given its code in the next word, so what it reads is only
# data; any other's: -e.
_SOURCE_OPTIONS = {"node": r"-e|-p|--eval|--print", "php": r"-r|-f"}
_STDIN_NAMES = ("-", "/dev/stdin", "/dev/fd/0", "/proc/self/fd/0")
# A shell's options, read in full: which of them take a value decides which word is the code, and
# some choose it (-s; zsh's -o SHIN_STDIN). Only what's known to do neither, in any shell.
_SHELL_FLAGS = frozenset("efilnuvx")
_SHELL_OPTION_NAMES = frozenset({"pipefail", "errexit", "nounset", "xtrace", "verbose", "noglob", "noclobber", "posix",
                                 "extglob", "globstar", "nullglob"})
_SHELL_VALUED = ("--rcfile", "--init-file")
_SHELL_LONGS = ("--norc", "--noprofile", "--login", "--posix", "--noediting", "--verbose", "--restricted")
# These change what a later word of the script runs.
_CHANGES_WHAT_RUNS = frozenset({"alias", "enable", "hash"})
# What may join the words of a [[ ... ]]: comparisons and a regex's alternatives, none of them run.
_TEST_OPERATORS = ("&&", "||", "<", ">", "|")
# [[ evaluates these operands as arithmetic, which runs any $(...) in them, single-quoted or
# held in a variable (a[$(cmd)]). It parses its operators before expanding, so one can't hide in $x.
_TEST_ARITHMETIC = frozenset({"-eq", "-ne", "-lt", "-le", "-gt", "-ge", "-v", "-R"})
# Builtins that evaluate a word as a variable name or arithmetic, running a subscript's
# $(...) however it is quoted.
_SUBSCRIPT = re.compile(r"\[[^\]]*[$`]")
_EVALUATES_NAMES = frozenset({"declare", "typeset", "local", "readonly", "export", "read", "unset", "mapfile",
                              "readarray", "getopts", "test", "[", "let"})
# Variables that change which program runs or what it loads.
_PROGRAM_VARIABLES = re.compile(r"(PATH|LD_\w+|DYLD_\w+|BASH_ENV|ENV|IFS|CDPATH|ZDOTDIR|PYTHONINSPECT)=")
_OUTPUT_REDIRECTS = (">", ">>", ">|", "&>", "&>>", "<>")
_REDIRECTS = (*_OUTPUT_REDIRECTS, "<", "<<<", ">&", "<&")


@dataclass
class ShellPart:
    """One simple command a shell command runs."""
    words: list[str]        # as the shell runs them, patterns expanded; a word only the run knows as written
    line: str               # as written, known variables substituted
    cwd: str | None         # where it runs (None: after a cd brindle can't follow)
    unknown: bool = False   # a word only the run knows ($x, a $(...)'s output, a pattern it can't expand)
    writes: list[str] = field(default_factory=list)    # the files its redirections write
    reads: list[str] = field(default_factory=list)     # the files its redirections read
    # Its words with each pattern as written (for _globs_excluded), whether one has a
    # pattern, and whether a leading assignment or a redirection does.
    written: list[str] = field(default_factory=list)
    globs: bool = False
    data: bool = False    # a $(...) supplies a message (SUBSTITUTION_DATA_OPTIONS)
    # A word the shell expands (a tilde, a pattern): no allow rule's words are what it runs;
    # a tilde reaches outside the worktree, so nothing with one only reads (readonly_pipeline).
    expanded: bool = False
    tilde: bool = False
    assigned: bool = False
    redirect_glob: bool = False
    references: list[tuple[str, ...]] = field(default_factory=list)    # expanded variable names per word
    # Words and redirection targets only the run knows, as written (prints_credentials fails
    # closed on them when the command names a credential store).
    unresolved: list[str] = field(default_factory=list)
    # With ``cwd`` None: every folder it may run in, when brindle knows them all (after
    # cd x; ... it is x, or where the shell was if that cd failed). Empty: anywhere.
    places: list[str] = field(default_factory=list)
    # Per word of ``written``: whether the shell expands it as a pattern of names.
    patterned: list[bool] = field(default_factory=list)
    expansions: list[list[str]] = field(default_factory=list)    # names supplied by each written word
    dotglob: bool = False    # a pattern selects dot entries where it runs (_PartReader.options)
    loop: tuple = ()        # read snapshots must be safe for every command of each enclosing loop
    preceded_by_write: bool = False    # a later snapshot cannot assume earlier writes left its matches intact
    opaque: bool = False    # runtime code input: its synthesized syntax ask is not a readable part's ask


class _Unverifiable(ValueError):
    """What brindle can't verify wherever it is (an eval of what only the run
    knows): the unverifiable answer even where nothing would have asked."""


class _OpaqueCode(_Unverifiable):
    """Code supplied at runtime that a rewrite cannot make checkable."""


class _Malformed(_Unverifiable):
    """Syntax the shell itself won't accept: an unclosed quote or structure."""


class _DenyMayCover(_Unverifiable):
    """A deny rule may cover what a part does: what no rule covers doesn't
    run it, and neither does the opt-in that runs what brindle can't read."""


def _is_stdin(word: str | None) -> bool:
    """Whether a script name is the program's own input, however it's spelled (/dev/./stdin)."""
    # The shell's own names (Git Bash has /dev/stdin too), so spelled as POSIX paths on Windows as well.
    return word is not None and posixpath.normpath(re.sub(r"[/\\]+" if pathkeys.windows() else "/+", "/",
                                                          word)) in _STDIN_NAMES


def _shell_source(program: str, args: list[str]) -> tuple[bool, str | None]:
    """Whether a shell's ``args`` give it code to run (-c) rather than a script, and
    that word; None: it runs what it reads. -c takes no value of its own: the code is
    the first operand once options end, wherever -c stood. Raises for an option it
    doesn't know, since what that option consumes decides which word runs."""
    if program == "fish":    # its -c does take the next word
        if args[:1] == ["-c"] and len(args) > 1:
            return True, args[1]
        if args and args[0].startswith("-"):
            raise _Unverifiable("an option that may change which word runs")
        return False, args[0] if args else None
    code, at = False, 0
    while at < len(args):
        arg = args[at]
        if arg in ("--", "-"):
            at += 1
            break
        if not arg.startswith(("-", "+")):
            break
        at += 1
        if arg in _SHELL_VALUED:
            at += 1
        elif arg not in _SHELL_LONGS:
            letters = arg[1:]
            if not letters or not set(letters) <= _SHELL_FLAGS | {"c", "o", "O"}:
                raise _Unverifiable("an option that may change which word runs")
            code |= arg[0] == "-" and "c" in letters
            named = letters.count("o") + letters.count("O")
            if not set(args[at:at + named]) <= _SHELL_OPTION_NAMES:
                raise _Unverifiable("an option that may change which word runs")
            at += named
    source = args[at] if at < len(args) else None
    if code and source is None:
        raise _Unverifiable("a -c with no code")
    return code, None if not code and _is_stdin(source) else source


def _source_word(program: str, args: list[str]) -> str | None:
    """The word holding what an interpreter runs, its code or its script; None when
    it runs what it reads, or brindle can't determine which word it is."""
    if program in ("deno", "bun"):
        return None    # a subcommand first, then its own options
    if program in ("python", "python3"):
        at, inspects = 0, False
        while at < len(args):
            arg = args[at]
            at += 1
            if _is_stdin(arg):
                return None
            if not arg.startswith("-"):
                return None if inspects else arg
            if arg in ("-W", "-X"):
                at += 1    # its value, whatever that looks like
            elif not re.fullmatch(r"-[WX].+", arg):
                found = re.fullmatch(r"-([bBdEiIOPqsSuvx]*)([cm]?)", arg)
                if found is None:
                    return None
                inspects |= "i" in found.group(1)    # it goes on to run what it reads
                if found.group(2):
                    return None if inspects or at >= len(args) else args[at]
        return None
    first = args[0] if args else None
    if first is None or _is_stdin(first):
        return None
    if not first.startswith("-"):
        return first
    # Only as its first word: before it, an option may take any word as its value (perl -I -e);
    # and with nothing after it that goes on to run what it reads (lua -e x -).
    code = len(args) > 1 and re.fullmatch(_SOURCE_OPTIONS.get(program, r"-[a-zA-Z0-9]*[eE]"), first)
    return args[1] if code and not any(arg in ("-", "-i") for arg in args[2:]) else None


class _PartReader:
    def __init__(self, req: Request, *, credential_scan: bool = False, snapshot_loops: bool = False,
                 code_input: bool = False):
        self.req = req
        self.credential_scan = credential_scan
        self.snapshot_loops = snapshot_loops
        self.code_input = code_input
        self.opaque = False
        self.fed = False    # what's being read inherits a pipe's input
        self.input_stays = False    # an exec gave the shell input: everything after it reads that
        self.cwd: str | None = req.cwd or req.worktree or None
        self.settled = self.cwd    # where the shell is once a cd's && chain ends, whether the cd ran or not
        # Every folder the shell may be in, whichever of its cds ran (None: anywhere). It only
        # grows: a cd may fail, and a subshell's cd may not last.
        self.places: set[str] | None = {self.cwd} if self.cwd else None
        self.parts: list[ShellPart] = []
        self.unread = False   # the splitter couldn't read the whole command (parts are what scan() found)
        self.named: list[str] = []    # assignment values and loop lists, resolved (_Flattener.named)
        self.wrote = False    # an earlier part may have made files a later pattern would match
        self.glob_options = False    # an inner shell's options may change pattern expansion
        self.expanded = self.tilde = False    # the part being read's ShellPart.expanded and .tilde
        # The subshell the part being read runs in (_Flattener.scopes), and dotglob as each
        # subshell last left it: one starts from its parent's, and its changes stay in it.
        self.scope: tuple = ()
        self.ids = itertools.count()
        self.options: dict[tuple, bool] = {}
        self.arrays: list[tuple[list[str], bool]] = []    # each array list scan() met, and dotglob there
        self.loop: tuple = ()

    def dotglob(self) -> bool:
        """dotglob in the current subshell: as it left it, else as its nearest parent did."""
        scope = self.scope
        return next((self.options[scope[:n]] for n in range(len(scope), -1, -1) if scope[:n] in self.options), False)

    def scan(self, command: str) -> None:
        """Inspect recognizable commands even when the full script isn't verifiable.

        This only supplies evidence for a hard deny, never for an allow. The
        lexer retains its prefix on failure; unsupported groups don't discard
        simple commands elsewhere in the token stream.
        """
        tokens: list[tuple] = []
        _script_tokens(command, credential_scan=True, partial=tokens)
        # The simple commands between separators, and arrays' lists (f=(...): words, not commands).
        entries: list[tuple[str, list[tuple], str]] = []
        chunk: list[tuple] = []
        array: list[tuple] | None = None
        for token in [*tokens, ("op", ";", False)]:
            if token[0] != "op" or token[1] not in (*_SCRIPT_SEPARATORS, ";;", "(", ")"):
                chunk.append(token)
            elif array is not None:
                array += chunk
                if token[1] == ")":
                    entries.append(("array", array, ")"))
                    array = None
            elif token[1] == "(" and chunk and chunk[-1][0] == "word" and re.fullmatch(r"[A-Za-z_]\w*\+?=",
                                                                                         chunk[-1][1].raw):
                array = []
            else:
                entries.append(("cmd", chunk, token[1]))
            if token[0] == "op" and token[1] in (*_SCRIPT_SEPARATORS, ";;", "(", ")"):
                chunk = []
        # The subshells, as spans of entries: ( ... ), and a group, loop or if piped or put in the background.
        spans = self.subshell_spans(entries)
        outer = self.scope
        case_patterns: list[bool] = []
        for k, (kind, chunk, sep) in enumerate(entries):
            before = entries[k - 1][2] if k else ""
            own = (next(self.ids),) if before in ("|", "|&") or sep in ("|", "|&", "&") else ()
            self.scope = outer + tuple(found for start, end, found in spans if start <= k <= end) + own
            if kind == "array":
                self.arrays.append(([t[1].raw for t in chunk if t[0] == "word"], self.dotglob()))
                continue
            while chunk and chunk[0][0] == "word" and chunk[0][1].plain() in (*_SCRIPT_OPENERS, "!"):
                chunk = chunk[1:]
            head = chunk[0][1].plain() if chunk and chunk[0][0] == "word" else None
            if head == "case":
                case_patterns.append(True)
            elif head == "esac" and case_patterns:
                case_patterns.pop()
            elif chunk and not (case_patterns and case_patterns[-1]):
                line = " ".join(t[1].raw if t[0] == "word" else t[1] for t in chunk if t[0] != "heredoc")
                try:
                    self.part(line, False)
                except ValueError:
                    pass
            if case_patterns and sep == ")":
                case_patterns[-1] = False
            elif case_patterns and sep == ";;":
                case_patterns[-1] = True
        self.scope = outer

    def subshell_spans(self, entries: list[tuple[str, list[tuple], str]]) -> list[tuple[int, int, int]]:
        """scan()'s subshells as (first entry, last entry, id), outermost first."""
        spans: list[tuple[int, int, int]] = []
        opened: list[tuple[int, bool]] = []    # a group, loop or if: where, and whether a pipe runs into it
        parens: list[int] = []
        cases = 0
        for k, (kind, chunk, sep) in enumerate(entries):
            if kind != "cmd":
                continue
            before = entries[k - 1][2] if k else ""
            words = [t[1].plain() for t in chunk if t[0] == "word"]
            leading = list(itertools.takewhile(lambda w: w in (*_SCRIPT_OPENERS, "!"), words))
            opened += [(k, before in ("|", "|&")) for w in leading if w in ("{", "if", "while", "until")]
            rest = words[len(leading):]
            if rest[:1] == ["for"]:
                opened.append((k, before in ("|", "|&")))
            cases += (rest[:1] == ["case"]) - (rest[:1] == ["esac"] and cases > 0)
            if rest[:1] in (["}"], ["done"], ["fi"]) and opened:
                start, piped = opened.pop()
                if piped or sep in ("|", "|&", "&"):
                    spans.append((start, k, next(self.ids)))
            if sep == "(" and not cases:
                parens.append(k + 1)
            elif sep == ")" and not cases and parens:
                spans.append((parens.pop(), k, next(self.ids)))
        return sorted(spans)

    def read(self, command: str, definite: bool = True, chains: bool = True) -> None:
        """``command``'s parts; ``definite``: whether it surely runs in this
        shell (an eval's words inside an if or a pipeline may not); ``chains``:
        whether a cd's && chain is followed in it (not in an eval's words)."""
        # Read with the scan's tolerance: what even that can't is no shell syntax at all.
        tokens = _script_tokens(command, credential_scan=True, code_input=self.code_input)
        if tokens is None:
            raise _Malformed("unclosed syntax")
        try:
            _script_tree(_script_items(tokens))
        except _Malformed:
            raise
        except ValueError:
            pass    # syntax that's fine but isn't read (a case, a function): the flattener's to refuse
        readers = _heredoc_readers(tokens)
        if readers & _RUNS_ITS_INPUT:
            raise _Unverifiable("a shell runs its input as commands")
        if readers & _CODE_RUNNERS:
            raise ValueError("a heredoc a program may run as code")
        flattener = _Flattener(self.cwd or "", credential_scan=self.credential_scan, reading=not self.credential_scan,
                               snapshot_loops=self.snapshot_loops, code_input=self.code_input)
        flattener.ids, flattener.scope = self.ids, self.scope
        flattener.loop = self.loop
        try:
            flattener.script(command, {})
        except ValueError:
            if not self.credential_scan:
                raise
            self.unread = True
            self.scan(command)
            return
        self.named += flattener.named
        outer, shell, loop = self.fed, self.scope, self.loop
        for line, sure, (chained, leads), fed, scope, inside in zip(
                flattener.out, flattener.definite, flattener.chained, flattener.fed, flattener.scopes, flattener.loops):
            self.fed = outer or fed or self.input_stays
            self.scope = scope
            self.loop = inside
            try:
                self.part(line, definite and sure, chains and chained, chains and leads)
            except _OpaqueCode:
                if not self.code_input:
                    raise
                self.parts[-1].opaque = True
                self.opaque = self.wrote = True
        self.fed, self.scope, self.loop = outer, shell, loop

    def inner(self, command: str) -> None:
        """A substitution's commands: they run in a subshell of their own."""
        kept = self.cwd, self.settled, self.expanded, self.tilde, self.places, self.scope
        self.settled = self.cwd
        self.scope += (next(self.ids),)
        self.read(command)
        self.cwd, self.settled, self.expanded, self.tilde, self.places, self.scope = kept

    def part(self, line: str, definite: bool, chained: bool = False, leads: bool = False) -> None:
        """One simple command; ``chained``: it runs only if the one before it
        succeeded (_Flattener.chained); ``leads``: what follows it runs only if
        it succeeded."""
        tokens = _script_tokens(line, credential_scan=self.credential_scan, code_input=self.code_input)
        if tokens is None or any(t[0] == "heredoc" for t in tokens):
            raise ValueError("unreadable syntax")
        if not chained:
            self.cwd = self.settled
        part = ShellPart([], line, self.cwd, loop=self.loop, preceded_by_write=self.wrote)
        self.expanded = self.tilde = False
        program: str | None = None
        runner_unknown, env_assignments = False, False
        # A [[ ... ]] until its ]]: bash parses it before expanding, so its words are neither
        # split nor taken as patterns of names, and its operators join no commands.
        testing = bool(tokens) and tokens[0][0] == "word" and tokens[0][1].raw == "[["
        tested = False
        i = 0
        while i < len(tokens):
            token = tokens[i]
            if testing and token[0] == "op":
                if token[1] not in _TEST_OPERATORS:
                    raise _Malformed("a [[ test it can't read")
                i += 1
                continue
            if testing and token[1].raw == "]]":
                testing, tested = False, True
            elif tested and token[0] == "word":
                raise _Malformed("words after a [[ test")
            elif testing and re.sub(r"[\"'\\]", "", token[1].raw) in _TEST_ARITHMETIC:
                raise _Unverifiable("a [[ test that evaluates arithmetic may run what it reads")
            if token[0] == "op":
                if token[1] not in _REDIRECTS or i + 1 >= len(tokens) or tokens[i + 1][0] != "word":
                    raise ValueError("unreadable syntax")
                previous = tokens[i - 1] if i else None
                if previous is not None and previous[0] == "word" and previous[1].raw.isdigit() and not token[2]:
                    part.words.pop()    # the 2 of 2>&1 names a descriptor
                    part.written.pop()
                    part.patterned.pop()
                    part.expansions.pop()
                    part.references.pop()
                    if not part.words:
                        program = None    # (...) 2>&1: it was no program either
                self.redirect(part, token[1], tokens[i + 1][1])
                i += 2
                continue
            word = token[1]
            if program is None and _ASSIGNMENT.match(word.raw):
                # IFS= read is the usual way to read a line, and reaches nothing else.
                reading = word.raw == "IFS=" and i + 1 < len(tokens) and tokens[i + 1][0] == "word" and (
                    tokens[i + 1][1].raw == "read")
                if word.raw.startswith("CDPATH="):
                    raise _Unverifiable("CDPATH changes where a cd leads")
                if _PROGRAM_VARIABLES.match(word.raw) and not reading:
                    raise ValueError("an assignment that changes the program")
                for inner in word.substitutions:
                    self.inner(inner)
                part.assigned = True
                i += 1
                continue
            data = (len(part.words) >= 3 and len(word.substitutions) == 1
                    and (word.raw.startswith('"$(') and word.raw.endswith(')"')
                         or word.raw.startswith('"`') and word.raw.endswith('`"')) and not word.refs
                    and part.words[-1] in SUBSTITUTION_DATA_OPTIONS.get((part.words[0], part.words[1]), ()))
            names, known, written = self.word(word, names=not testing)
            if data:
                names, known, written = [_SUBSTITUTED], True, None
                part.data = True
            if program is None:
                if not known or len(names) != 1 or written is not None:
                    raise ValueError("a program only the run knows")
                program = os.path.basename(names[0])
                env_assignments = program == "env"
            else:
                # A fully quoted env assignment stays one argument and cannot
                # select the executable; an unquoted value can split into words.
                env_value = (env_assignments and not word.substitutions
                             and re.fullmatch(r'[A-Za-z_]\w*="(?:[^"\\]|\\.)*"', word.raw)
                             and not _PROGRAM_VARIABLES.match(word.raw))
                runner_unknown |= not known and not env_value
                env_assignments &= bool(_ASSIGNMENT.match(word.raw))
            part.words += names
            part.references.extend([tuple(ref[2] for ref in word.refs)] * len(names))
            part.written.append(written or (names[0] if known else word.raw))
            part.patterned.append(written is not None)
            part.expansions.append(names)
            if not known:
                part.unresolved.append(word.raw)
            part.globs |= written is not None
            part.unknown |= not known
            i += 1
        if testing:
            raise _Malformed("a [[ test left open")
        part.expanded, part.tilde = self.expanded, self.tilde
        part.places = sorted(self.places) if part.cwd is None and self.places else []
        if program is None:
            if part.writes or part.reads:
                raise ValueError("a redirection without a command")
            return
        # printf -v takes its name attached too (-va[...]).
        evaluating = program in _EVALUATES_NAMES or program == "printf" and any(
            word.startswith("-v") for word in part.words)
        if evaluating and any(_SUBSCRIPT.search(word) for word in part.written):
            raise _Unverifiable(f"{program} evaluates its words, which may run what they hold")
        if program == "eval" and not (part.unknown or part.expanded or part.writes or part.reads):
            # The command its literal words make, run where the eval runs (if it surely does).
            self.read(" ".join(part.words[2 if part.words[1:2] == ["--"] else 1:]), definite, chains=False)
            return
        if program == "eval":
            if not (part.globs or part.redirect_glob
                    or any(path in part.unresolved for path in (*part.reads, *part.writes))):
                if self.code_input:
                    part.unknown = False
                    part.unresolved.clear()    # only eval's code words remain unknown
                    self.parts.append(part)
                raise _OpaqueCode("eval runs what only the run knows")
            raise _Unverifiable("eval runs what only the run knows")
        if (program in ("source", ".") and self.code_input and len(part.words) >= 2
                and part.words[1].startswith("<(") and part.unresolved == [part.words[1]]
                and not (part.globs or part.redirect_glob)):
            part.unknown = False
            part.unresolved.clear()
            self.parts.append(part)
            raise _OpaqueCode("source runs process output")
        if program in ("source", ".") or program in _WRAPPERS and runner_unknown and not self.credential_scan:
            raise ValueError(f"{program} runs what only the run knows")
        part.dotglob = self.options[self.scope] = _dotglob_after(part, self.dotglob())
        self.parts.append(part)
        if program == "exec" and (self.fed or part.reads):
            self.input_stays = True
        if not self.credential_scan:
            self.handed_code(part, program)
        if program in ("cd", "pushd"):
            # What runs only if the cd succeeded (cd x && ...) runs where it leads; anything else
            # after it (after ; or ||, past an if or a pipeline) runs where it may or may not have
            # led: somewhere unknown, unless that is where the shell already is.
            target = self.directory(part.words[1:], part.unknown)
            self.move(part.words[1:], part.unknown, definite)
            if target != self.cwd:
                self.settled = self.settled if target == self.settled else None
                self.cwd = target if leads else self.settled
        elif part.writes or not _readonly_part(replace(self.req, cwd=self.cwd), part.words):
            self.wrote = True

    def handed_code(self, part: ShellPart, program: str) -> None:
        """Read the code a part names as if written out (bash -c 'a; b', trap 'a' EXIT).
        Raises for what will run that can't be read that way: code only the run
        knows, or a program that runs what it's fed, and is fed."""
        if program in _CHANGES_WHAT_RUNS and len(part.words) > 1:
            raise _Unverifiable(f"{program} changes what a later word runs")
        if program == "trap":
            args = part.words[1:2] if part.words[1:2] != ["--"] else part.words[2:3]
            if args and args[0] in part.unresolved:
                raise _Unverifiable("trap runs what only the run knows")
            if args and args[0] not in ("-", "-l", "-p", ""):
                if part.words[1] != "--" and args[0].startswith("-"):
                    raise _Unverifiable("an option that may change which word runs")
                self.inner(args[0])
            return
        names = [_runner_name(word) for word in part.words]
        if names[0] == "env" and any(word.startswith(("-S", "--split-string")) for word in part.words[1:]):
            raise _Unverifiable("env -S runs a string")
        at = 0 if names[0] not in _TOOL_RUNNERS - _RUNS_ITS_INPUT else next(
            (n for n, name in enumerate(names) if name in (_RUNS_ITS_INPUT - _SOURCES) | _INTERPRETERS | _COMMAND_READERS),
            None)
        if at is None:
            return
        name, args = names[at], part.words[at + 1:]
        fed = self.fed or bool(part.reads)
        if name in _INTERPRETERS or name in _SHELLS:
            code, source = _shell_source(name, args) if name in _SHELLS else (False, _source_word(name, args))
            if name.startswith("python") and "PYTHONINSPECT=" in part.line:    # env PYTHONINSPECT=1 python3 -c x
                source = None
            if source in part.unresolved or source is None and any(arg in part.unresolved for arg in args):
                if (self.code_input and source is not None and source.startswith("<(")
                        and part.unresolved == [source]):
                    part.unknown = False    # only this process output is left to the person
                    part.unresolved.clear()
                    raise _OpaqueCode(f"{name} runs process output")
                raise _Unverifiable(f"{name} runs what only the run knows")
            if source is None and fed:
                if self.code_input:
                    for path in part.reads:
                        if path.startswith("<(") and path in part.unresolved:
                            # Exempt the code input, keeping any unresolved output target.
                            part.unresolved.remove(path)
                raise _OpaqueCode(f"{name} runs what it is fed")
            if code:
                # nullglob drops unmatched words instead of passing them literally.
                # Keep pattern proofs conservative inside that shell.
                previous = self.glob_options
                self.glob_options |= "nullglob" in args[:args.index(source)]
                try:
                    self.inner(source)
                finally:
                    self.glob_options = previous
        elif name == "sqlite3" and len(args) > 1 and not any(arg.startswith("-") for arg in args):
            return    # a database and its SQL: it reads nothing it's fed
        elif fed and (name in _RUNS_ITS_INPUT or name in _COMMAND_READERS):
            raise _Unverifiable(f"{name} runs what it is fed")

    def move(self, args: list[str], unknown: bool, definite: bool) -> None:
        """A cd's mark on ``places``: where it may lead joins them. A folder
        that isn't there now may be anything by the time it runs (a link an
        earlier part makes, a cdable_vars name), and a relative cd that may
        run many times may walk anywhere, so either means anywhere."""
        args = [a for a in args if a != "--"]
        if self.places is None:
            return
        if unknown or len(args) > 1 or args and args[0].startswith("-"):
            self.places = None
            return
        target = _shell_expanduser(args[0] if args else "~")
        reached = {os.path.normpath(os.path.join(place, target)) for place in self.places}
        if not os.path.isabs(target) and not definite or not all(os.path.isdir(place) for place in reached):
            self.places = None
            return
        self.places |= reached

    def word(self, word: _Word, *, names: bool = True) -> tuple[list[str], bool, str | None]:
        """What ``word`` stands for, whether brindle knows it before it runs,
        and the pattern it is (a leading ~ expanded), if it is one; ``names``
        False: the shell doesn't expand a pattern here (in a [[ test)."""
        for inner in word.substitutions:
            self.inner(inner)
        raw = word.raw
        if (self.cwd is not None and any(ref[2] == "PWD" for ref in word.refs)
                and _home_kept((_OUTERMOST.get() or self.req.command or "").replace("\\\n", ""), "PWD")):
            # PWD follows this part's cwd, including a successful cd chain. Never
            # trust it if any command may assign it, even in a nested script.
            raw = _Flattener(self.cwd).text(word, {"PWD": ("lit", self.cwd)})
        text = re.sub(r"\\.", "", _unquoted(raw))
        if word.substitutions or re.search(r"\$[\w{(@*#?!$-]", text):    # "^$": a $ before a quote is literal
            return [raw], False, None
        bare = re.sub(r'"(?:[^"\\]|\\.)*"', "", text).replace("'", "")
        try:
            value, = shlex.split(raw)
        except ValueError:
            return [raw], False, None
        if re.search(r"\{[^}\s]*,", bare):
            self.expanded = True
            return [raw], False, None    # a brace expansion
        if bare.startswith("~"):
            if not re.match(r"~(/|$)", raw):
                return [raw], False, None    # ~user, ~+
            value = _shell_expanduser(value)
            self.expanded = self.tilde = True
        elif re.search(r"[=:]~", bare):
            self.expanded = self.tilde = True    # bash may expand it (path=~/x) or not
        if names and re.search(r"[*?]|\[.+\]", bare):    # an unclosed [ (test's) is literal
            names = self.expand(value)
            # An unmatched pattern stays literal to the shell, but a program
            # may still interpret it (git push's wildcard refspecs).
            self.expanded |= names != []
            return ([raw], False, value) if names is None else (names or [value], True, value)
        return [value], True, None

    def expand(self, pattern: str) -> list[str] | None:
        """The names ``pattern`` matches where it runs, None when brindle
        can't know them before it runs."""
        if self.glob_options:
            raise _Unverifiable("a shell option may remove unmatched words")
        if self.wrote or self.cwd is None and not os.path.isabs(pattern):
            return None
        if "[:" in pattern or "[=" in pattern or "[." in pattern:
            return None
        return _bounded_glob(pattern, self.cwd)

    def redirect(self, part: ShellPart, op: str, target: _Word) -> None:
        names, known, pattern = self.word(target)
        name = names[0] if known and len(names) == 1 and pattern is None else None
        null_device = name == "/dev/null"     # as written: on Windows the join below makes it C:\dev\null
        if op == "<<<":
            return    # a here-string: the program's input
        part.redirect_glob |= pattern is not None    # it can select a protected file
        if op in (">&", "<&") and name is not None and (name == "-" or name.isdigit()):
            return
        # A name only the run knows stays as written (not absolute): read_parts and the groups take it so.
        if name is None:
            name = target.raw
            part.unresolved.append(name)
        elif self.cwd is not None or os.path.isabs(name):
            name = os.path.join(self.cwd or "", name)
            # The storage check must follow links before interpreting "..".
            if not self.credential_scan:
                name = os.path.normpath(name)
        elif self.code_input:
            # A literal relative target is still unknown when a cd may have failed.
            name = target.raw
            part.unresolved.append(name)
        if op == "<":
            part.reads.append(name)
        elif not (null_device or name == "/dev/null"):
            part.writes.append(name)

    def directory(self, args: list[str], unknown: bool) -> str | None:
        """Where a cd to ``args`` leads, when brindle can follow it."""
        args = [a for a in args if a != "--"]
        if unknown or len(args) > 1 or args and args[0].startswith("-"):
            return None
        target = _shell_expanduser(args[0] if args else "~")
        if self.cwd is None and not os.path.isabs(target):
            return None
        target = os.path.normpath(os.path.join(self.cwd or "", target))
        return target if os.path.isdir(target) else None


@_whole_command
def shell_parts(req: Request, why: list[ValueError] | None = None, *,
                snapshot_loops: bool = False) -> list[ShellPart] | None:
    """The simple commands ``req``'s shell command runs (ShellPart), or None
    when brindle can't verify what it runs (see the section above; ``why``
    gets the reason)."""
    if req.kind != "bash" or not req.command:
        return None
    reader = _PartReader(req, snapshot_loops=snapshot_loops)
    try:
        reader.read(req.command)
    except ValueError as e:
        if why is not None:
            why.append(e)
        return None
    return reader.parts or None


def _opaque_code_parts(req: Request) -> list[ShellPart] | None:
    """Parts when only runtime code input is unreadable, else None.

    This second pass classifies an unresolved ask; it never approves a command.
    Continue past opaque code so a later expansion or unsupported construct
    still returns to the agent for rewriting.
    """
    reader = _PartReader(req, code_input=True)
    try:
        reader.read(req.command)
    except ValueError:
        return None
    if reader.opaque and all(not (part.unknown or part.unresolved or part.globs or part.redirect_glob)
                             for part in reader.parts):
        return reader.parts
    return None




def _unread(word: str) -> bool:
    """Whether a ShellPart word is one only the run knows (kept as written)."""
    return bool(re.search(r"`|\$[\w{(@*#?!$-]|[*?]|\[.+\]|\{[^}\s]*,", word))


def _wild_match(rule: Rule, part: ShellPart) -> bool:
    """Whether ``rule`` could match ``part`` once the run supplies the words
    only it knows: a rule about a program (a push, a forced git command, a
    recursive rm, a command's leading words) where the part runs it. A
    pattern that may match anywhere in a command (``*daemon.json*``) is
    matched against what brindle can read of it (a variable known or not as
    written, a pattern expanded), as it is against what an interpreter's
    code names; only a person's own such pattern also covers the words only
    the run knows."""
    program = os.path.basename(part.words[0])
    if rule.match_type in ("git-push", "push", "git-force"):
        if program != "git":
            return False
        args = part.words[1:]
        while args and args[0].startswith("-") and not _unread(args[0]):    # global options
            args = args[2:] if args[0] in ("-C", "-c") else args[1:]
        sub = args[0] if args and not _unread(args[0]) else None
        if rule.match_type == "git-force":
            return sub not in _GIT_UNFORCED    # a force flag discards nothing in these
        return sub in (None, "push")
    if rule.match_type == "rm-destructive":
        return program == "rm" and not _plain_rm(part.written)
    if rule.match_type not in MATCH_TYPES:
        return True
    fixed = re.split(r"[*?\[]", rule.match, maxsplit=1)[0] if rule.match_type == "glob" else rule.match
    fixed = " ".join(fixed.split())
    if not fixed:
        # A person's own pattern may match what only the run knows ($x, a
        # $(...)'s output naming the file): written out, it would be denied.
        # A preset's (*daemon.json*) is left to the OS sandbox, or no
        # command with a variable would run unasked.
        return rule.source != "preset" and part.unknown
    head = []    # the words before the first one only the run knows
    for word in part.words:
        if _unread(word):
            break
        head.append(word)
    known = " ".join(" ".join(head).split())
    return known.startswith(fixed) or fixed.startswith(known)


def _pathspecs(part: ShellPart) -> bool:
    """A git command with every pattern after ``--``: git takes the names
    they expand to only as paths (the restrictions still see the names)."""
    if os.path.basename(part.words[0]) != "git" or "--" not in part.written:
        return False
    return not any(re.search(r"[*?]|\[.+\]", word) for word in part.written[:part.written.index("--")])


def _without_pattern(part: ShellPart, *, scripts: bool = False) -> list[str]:
    """A part's words as written, a grep's search pattern (quoted: it names no
    file, and its [:alpha:] reads like one brindle can't expand) replaced by
    plain text. Its pattern is its first operand when no option gives one; it
    may instead be a word an option takes (-m 1), which leaves the pattern
    among the names. Options it doesn't know (--fi is --file) leave it all.
    ``scripts``: a sed's or awk's program too, for asking only what files
    they name: what a program does is _readonly_part's to read in the words."""
    words = part.written
    program = os.path.basename(words[0])
    if scripts and program in ("sed", "awk"):
        if any(re.match(r"-[^-]*[ef]|--(expression|file)", word) for word in words[1:]):
            return words
    elif program not in ("grep", "egrep", "fgrep"):
        return words
    else:
        for word in words[1:]:
            if re.match(r"-[^-]*[ef]", word) or word.startswith("--") and (
                    word.partition("=")[0] not in (*_GREP_FLAGS, *_GREP_VALUES)
                    or word.startswith(("--regexp", "--file"))):
                return words
    at = next((n for n, word in enumerate(words) if n and not word.startswith("-")), None)
    if at is None or part.patterned[at]:
        return words
    return [*words[:at], "pattern", *words[at + 1:]]


def _glob_patterns_overlap(left: str, right: str) -> bool:
    """Whether two * / ? patterns may share a string. Unsupported classes
    and a proof too large to finish are overlap, never proof of disjointness.
    Stars may also consume spaces and slashes: this overestimates shell globs."""
    # A simple bracket class consumes exactly one character. Widen it to ?:
    # disjointness still proves safety without evaluating ranges or locale.
    # Leave POSIX classes, collating symbols and unusual spellings unknown.
    left, right = (re.sub(r"\[[!^]?[A-Za-z0-9_-]+\]", "?", pattern) for pattern in (left, right))
    if "[" in left or "[" in right:
        return True
    pending = [(0, 0)]
    seen = set()
    while pending:
        i, j = pending.pop()
        if (i, j) in seen:
            continue
        seen.add((i, j))
        if len(seen) > 4096:
            return True
        if i == len(left) and j == len(right):
            return True
        a, b = left[i:i + 1], right[j:j + 1]
        if a == "*":
            pending.append((i + 1, j))
        if b == "*":
            pending.append((i, j + 1))
        if a and b and (a == b or a in "*?" or b in "*?"):
            pending.append((i if a == "*" else i + 1, j if b == "*" else j + 1))
    return False


def _patterns_may_restrict(rule: Rule, part: ShellPart) -> bool:
    """Only exclude a restriction when a required literal fragment cannot
    occur in any argument. Multiple glob matches add spaces between words,
    so cannot create a missing fragment. Ignore order and word boundaries
    deliberately: possible overlap keeps the existing conservative proof."""
    # Classes and shell quoting need more than this fragment proof. Quoting
    # introduced when joining arguments may itself match a textual rule.
    if rule.match_type in _LISTING_SAFE:
        literals = ["rm" if rule.match_type == "rm-destructive" else "git"]
    elif rule.match_type not in MATCH_TYPES or any(c in rule.match for c in "[\\\"'"):
        return True
    else:
        literals = re.split(r"[*?]", rule.match) if rule.match_type == "glob" else [rule.match]
    words = [*zip(part.written, part.patterned), *((path, False) for path in [*part.writes, *part.reads])]
    return all(any(_glob_patterns_overlap(word, f"*{fragment}*") if patterned else fragment in word
                   for word, patterned in words)
               for literal in literals for fragment in literal.split())


def _snapshot_read(req: Request, part: ShellPart, path_denies: list[Rule]) -> bool:
    """A bounded glob snapshot for reads, tests and git path operations.

    Snapshots may race with new files; other writers still need the stronger
    pattern proof. Unknown expansions, redirects and unknown working directories
    never qualify. Both the written and expanded invocation must qualify.
    """
    if (part.unknown or part.assigned or part.writes or part.reads or part.cwd is None or len(part.words) > 500
            or any("**" in word for word in part.written) or part.loop):
        return False

    def reading(words: list[str]) -> bool:
        args = words
        if args[:2] == ["uv", "run"]:
            args = args[2:]
        if args and _runner_name(args[0]) in ("python", "python3") and args[1:3] == ["-m", "pytest"]:
            args = args[2:]
        if args and args[0] == "pytest":
            return True
        if _snapshot_git(words):
            return True
        return words[0] != "tee" and _readonly_part(req, words)

    return reading(part.written) and reading(part.words) and _reads_clear(req, part.words, path_denies)


def _snapshot_git(words: list[str]) -> bool:
    """Git reads or stages named paths; never infer a subcommand from a glob.

    Conflict checkout is deliberately limited to its explicit side and path
    operands. Other writes still need the stronger pattern proof.
    """
    if words[:2] in (["git", "ls-files"], ["git", "add"]):
        args = words[2:]
    elif words[:3] in (["git", "checkout", "--theirs"], ["git", "checkout", "--ours"]):
        args = words[3:]
    else:
        return False
    if args[:1] == ["--"]:
        args = args[1:]
    return bool(args) and all(not arg.startswith("-") for arg in args)


def _snapshot_places(req: Request, part: ShellPart, path_denies: list[Rule]) -> list[ShellPart]:
    """Check a read after cd in every possible cwd, including where cd failed."""
    if (part.cwd is not None or not part.places or len(part.places) > _FLAT_LIMIT
            or part.preceded_by_write or part.loop or part.assigned or part.writes or part.reads):
        return [part]
    variants = []
    for place in part.places:
        at = replace(req, cwd=place, command=part.line)
        found = shell_parts(at)
        if found is None or len(found) != 1 or not _snapshot_read(at, found[0], path_denies):
            return [part]
        variants += found
    return variants


@_whole_command
def read_parts(req: Request, rules: list[Rule], checks: list[str] | None = None,
               why: list[ValueError] | None = None) -> tuple[list[ShellPart], Decision | None] | None:
    """``req``'s shell command as ShellParts with the deny (else ask) a rule
    gives any of them, or None when brindle can't verify it: it can't read
    the command (``why`` gets the reason), or a deny rule could match a word
    only the run knows."""
    from brindle.native.permissions import _joined

    def covered(reason: str) -> None:
        if why is not None:
            why.append(_DenyMayCover(reason))

    restrictions = [r for r in rules if r.kind == "bash" and r.decision in ("deny", "ask") and not r.expired()
                    and (not r.repo_root or bool(req.repo_root) and os.path.realpath(req.repo_root) == r.repo_root)]
    parts = shell_parts(req, why)
    if parts is None:
        return None
    loop_parts = [part for part in parts if part.loop]
    # The symbolic first pass proves that every loop body only reads and stays
    # in the directory the flattener knows. Only then may its glob lists become
    # individual literal bindings. A pattern substituted for "$f" is not one
    # invocation with every match: each iteration needs its own normal rules.
    def loop_readonly(part: ShellPart) -> bool:
        return (-1 not in part.loop and not (part.unknown or part.assigned or part.writes or part.reads)
                and part.cwd is not None and part.cwd == (req.cwd or req.worktree)
                and _readonly_part(req, part.written) and _readonly_part(req, part.words))

    if loop_parts and any(part.globs for part in loop_parts) and all(map(loop_readonly, loop_parts)):
        snapshots = shell_parts(req, snapshot_loops=True)
        if snapshots is not None and all(loop_readonly(part) for part in snapshots if part.loop):
            parts = snapshots
    path_denies = [r for r in rules if r.kind == "read" and r.decision == "deny" and r.match_type != "tracked"]
    parts = [variant for part in parts for variant in _snapshot_places(req, part, path_denies)]
    write_denies = any(r.kind in ("write", "edit") and r.decision == "deny" for r in rules)
    found = None
    for part in parts:
        at = replace(req, cwd=part.cwd or req.cwd)
        # Every folder it may run in: a proof about what it names must hold in each.
        places = [at] if part.cwd is not None else [replace(req, cwd=place) for place in part.places]
        named, operands = _without_pattern(part), _without_pattern(part, scripts=True)
        if write_denies and any(not os.path.isabs(path) for path in part.writes):
            return None    # a file only the run names: a deny may cover it
        if path_denies and any(not os.path.isabs(path) for path in part.reads):
            covered("a file only the run names")
            return None
        if part.data and any(_could_cover(rule, " ".join(part.words[:2])) for rule in restrictions):
            return None    # the message may be one a rule names
        # With the files it redirects to too: a deny on a name sees them.
        spans = [part.words, [*part.words, *part.writes, *part.reads]]
        if restrictions and part.globs and not part.unknown:
            # A snapshot may expand one operand to several files. Check each
            # file with the same command rules before granting any read/pathspec
            # exemption: an extra match must not hide an exact deny on one file.
            variants = _expansion_spans(part.expansions)
            if variants is None:
                covered("too many expanded commands to check their restrictions")
                return None
            for words in variants:
                spans += [words, [*words, *part.writes, *part.reads]]
        texts = [replace(at, command=_joined(words)) for words in spans]
        matched = _matching_restriction(texts, checks, restrictions, spans)
        if matched is not None and matched.decision == "deny":
            return parts, matched
        if part.globs and not part.unknown and _snapshot_git(part.written):
            # An explicit -- makes these pathspecs, but does not exempt their
            # expanded files from read denies (including staging a private file).
            denied = next((rule for rule in path_denies if not _reads_clear(at, part.words, [rule])), None)
            if denied is not None:
                return parts, Decision("deny", f"denied by {denied.source} rule {denied.id} ({denied.describe()})",
                                       denied)
        # An unmatched pattern (an API URL's ? too) needs no expansion proof
        # when neither its unchanged words nor a possible expansion can match
        # a restriction: a matching file can appear before the command runs. The
        # bounded matcher does not prove recursive ** forms unmatched: shells
        # can expand **/ across zero directories as well as several levels.
        literal_patterns = (not part.expanded and not part.unknown and matched is None
                            and not any(_patterns_may_restrict(rule, part) for rule in restrictions)
                            and not any("**" in word for word in part.written))
        if restrictions and (part.redirect_glob or part.globs and not literal_patterns
                             and not _snapshot_read(at, part, path_denies) and not (places and (
                _pathspecs(part) or all(_globs_excluded(place, [named], restrictions, path_denies,
                                                        [part.assigned], [("<", path) for path in part.reads])
                                        for place in places)))):
            return None    # a pattern a program may take as an option or a subcommand, or a protected file
        # awk reads operands too, but is not a READERS glob proof: a pattern
        # in its program position could expand to executable awk source.
        if path_denies and os.path.basename(part.words[0]) in (*READERS, "awk") and not (
                not part.unknown and not part.globs and _reads_only_stdin(part.written)
                or places and all(_reads_clear(place, operands, path_denies) for place in places)):
            # Where brindle can't tell, or a deny of the person's covers a file it names, it isn't
            # run for want of a rule. A project's .env the agent is working in is another matter
            # (cat .env), and the stores are prints_credentials'.
            kept = [r for r in path_denies if r.source != "preset"]
            if not places or not all(_reads_clear(place, operands, kept) for place in places):
                covered("it may read a file a deny covers, or where brindle can't tell")
            return None
        for path in part.reads:
            read = replace(req, kind="read", command=None, path=path)
            denied = next((r for r in path_denies if rule_matches(r, read)), None)
            if denied is not None:
                return parts, Decision("deny", f"denied by {denied.source} rule {denied.id} ({denied.describe()})",
                                       denied)
        if part.unknown:
            for rule in restrictions:
                if _wild_match(rule, part):
                    if rule.decision == "deny":
                        covered("a deny rule could match a word only the run knows")
                        return None
                    matched = matched or Decision("ask", f"{VERBS['ask']} by {rule.source} rule {rule.id} "
                                                         f"({rule.describe()})", rule)
        found = found or matched
    return parts, found


# -- .env uploads -------------------------------------------------------------------------------
#
# A command that sends a .env file over the network asks the person, whatever a preset, rule
# or saved action allows (_decide_as_written): it only ever gets stricter. It is read as
# tokens, pipeline by pipeline, since what a pipe or redirect feeds a sender is sent too;
# reading one (cat .env) sends nothing.

ENV_UPLOAD_RULE = "d-env-upload"
# Programs that can send a file to another host.
_ENV_SENDERS = (*NETWORK_PROGRAMS, "rsync", "socat", "rclone", "aws", "gcloud", "gsutil", "az", "gh", "kubectl")
# A command with one of these may carry data past a ; or a newline: it's read as one pipeline.
_ENV_CARRIERS = frozenset({"{", "for", "while", "until", "if", "case", "exec", "read", "mapfile", "readarray"})
# What may run a quoted word as a command line.
_ENV_CODE_RUNNERS = _SHELLS | {"eval", "ssh", "su", "watch", "trap", "env", "xargs"}
# The options that name a file a download writes.
_ENV_OUTPUT_OPTIONS = {"curl": re.compile(r"-[sSfLkvOgINiJq#]*o|--output"),
                       "wget": re.compile(r"-[qbvcNSr]*[Oo]|--output-document|--output-file|--append-output")}
# What copies a folder to another host: the letters of its options that take a value, and what makes it recurse.
_ENV_TREE_COPIERS = {"rsync": ("efBMT@", re.compile(r"-[^-efBMT@]*[rad]|--(?:recursive|archive|dirs|files-from)\b")),
                     "scp": ("cDFiJloPSX", re.compile(r"-[^-cDFiJloPSX]*r"))}
# rsync's common long options that take a value, and those that take none (--no-... too).
# Any other may take the word after it, so where one is, no word is known to be the destination.
_RSYNC_VALUED = frozenset("""--exclude --include --filter --exclude-from --include-from --files-from --rsh
    --rsync-path --bwlimit --timeout --contimeout --port --password-file --max-size --min-size --max-delete
    --chmod --chown --log-file --out-format --backup-dir --suffix --temp-dir --partial-dir --compare-dest
    --copy-dest --link-dest --compress-level --block-size --modify-window""".split())
_RSYNC_FLAGS = frozenset("""--verbose --quiet --checksum --archive --recursive --relative --update --inplace --append
    --dirs --mkpath --links --copy-links --copy-unsafe-links --safe-links --copy-dirlinks --keep-dirlinks --hard-links
    --perms --executability --acls --xattrs --owner --group --devices --specials --times --omit-dir-times --sparse
    --dry-run --whole-file --one-file-system --existing --ignore-existing --remove-source-files --delete
    --delete-before --delete-during --delete-delay --delete-after --delete-excluded --ignore-errors --force --partial
    --delay-updates --prune-empty-dirs --numeric-ids --ignore-times --size-only --compress --cvs-exclude --stats
    --human-readable --progress --itemize-changes --list-only""".split())
_ENV_TREE_LIMIT = 20000    # files looked at before a folder is taken to hold one


def _names_env_file(word: str) -> bool:
    """Whether a word, as a program gets it, names a .env file: on its own, attached to an
    option or behind @, < or = (curl -d@.env, -F f=<.env;type=x), or as a pattern matching one."""
    for piece in re.split(r"[;,{}]", word):
        if "://" in piece:
            continue    # a URL: what's on the other host
        for path in _argument_paths(piece):
            if pathkeys.windows():    # a quoted C:\proj\.env keeps its backslashes
                path = path.replace("\\", "/")
            name = path.lstrip("<@").rpartition("/")[2].lower()
            if re.match(r"\.env(?:ironment|elope)s?(?:\Z|[][()]|\s*\|)", name):    # only the word itself, as in jq's .environment
                continue
            if name.startswith(".env") or (name.startswith(".") and any(c in name for c in "*?[")
                                           and fnmatch.fnmatchcase(".env", name)):
                return True
    return False


def _can_send(command: str) -> bool:
    """Whether ``command`` runs a program that can send a file to another host."""
    if re.search(r"/dev/(?:tcp|udp)/", command):    # bash's own network redirection
        return True
    for program in _ENV_SENDERS:
        # conservative: a sender beside syntax the structured reader drops (@<(cat .env)) counts.
        calls = _program_invocations(command, program, loose=True, conservative=True)
        if program in _ENV_TREE_COPIERS:    # without a remote they copy locally
            calls = [words for words in calls
                     if any((":" in word or "$" in word) and not word.startswith("-") for word in words[1:])]
        if calls:
            return True
    return False


def _env_segment(segment: list[tuple], depth: int) -> tuple[bool, bool]:
    """For one command of a pipeline (_script_tokens' tokens): whether code inside it sends a
    .env file, and whether what it's given names one."""
    runner = any(t[0] == "word" and _runner_name(t[1].raw) in _ENV_CODE_RUNNERS for t in segment)
    words = [t[1].raw for t in segment if t[0] == "word"]
    output = _ENV_OUTPUT_OPTIONS.get(os.path.basename(_wrapped_forms(words)[-1][0])) if words else None
    sends = named = written = False
    previous = ""
    inner: list[str] = []
    for token in segment:
        if token[0] == "heredoc":
            body = "\n".join(token[1])
            if runner:
                inner.append(body)
            elif token[2]:
                inner += [span[2] for span in _substitution_spans(body) or []]
            continue
        if token[0] == "op":
            written = token[1] in (">", ">>", ">|", "&>", "&>>")
            continue
        inner += token[1].substitutions
        try:
            values = shlex.split(token[1].raw)
        except ValueError:
            values = [token[1].raw]
        for value in values:
            # A file written to, or one rsync is told to leave out, isn't sent.
            fetched = output and (output.fullmatch(previous) or output.match(value))    # -o x, -ox
            if not (written or fetched or previous == "--exclude" or value.startswith("--exclude=")):
                named |= _names_env_file(value)
                if runner and any(c.isspace() for c in value):
                    inner.append(value)
            previous = value
        written = False
    for code in inner:
        code_sends, code_names = _env_upload(code, depth + 1)
        sends |= code_sends
        # What a substitution's own sender was given isn't passed on to this command.
        named |= code_names and not _can_send(code)
    return sends, named


def _env_upload(command: str, depth: int = 0) -> tuple[bool, bool]:
    """Whether ``command`` sends a .env file over the network, and whether it names one."""
    tokens = _script_tokens(command, credential_scan=True) if depth < 5 else None
    if tokens is None:
        named = any(_names_env_file(word) for words in _segments(command) for word in words)
        return named and _can_send(command), named
    pipelines: list[list[list[tuple]]] = [[[]]]
    for token in tokens:
        if token[:2] == ("op", "\n") and len(pipelines[-1]) > 1 and not pipelines[-1][-1]:
            continue    # a line ending in | goes on to the next
        if token[0] == "op" and token[1] in (";", ";;", "\n", "&&", "||", "&"):
            pipelines.append([[]])
        elif token[0] == "op" and token[1] in ("|", "|&"):
            pipelines[-1].append([])
        else:
            pipelines[-1][-1].append(token)
    # A subshell, group, loop or variable holding the file: whatever sends may be sending it.
    whole = any(token[:2] == ("op", "(") for token in tokens)
    for segment in itertools.chain.from_iterable(pipelines):
        if segment and segment[0][0] == "word":
            word = segment[0][1]
            whole |= (word.raw in _ENV_CARRIERS or bool(_ASSIGNMENT.match(word.raw)
                      or word.raw in ("export", "readonly", "declare", "typeset", "local"))
                      and _env_segment([t for t in segment if t[0] == "word"], depth)[1])
    sends = named = False
    for pipeline in pipelines:
        upstream = False    # this command or one piped into it names a .env file
        for segment in pipeline:
            segment_sends, segment_names = _env_segment(segment, depth)
            upstream |= segment_names
            named |= segment_names
            sends |= segment_sends
            if upstream and not (sends or whole):
                sends = _can_send(" ".join(t[1].raw if t[0] == "word" else t[1]
                                           for t in segment if t[0] != "heredoc"))
    return sends or whole and named and _can_send(command), named


def _leads_to_env_file(path: str) -> bool:
    """Whether ``path``, or any link on the way to what it holds, is named as a .env file
    (-L and scp send what a link leads to). A chain too long to follow may."""
    for _ in range(40):    # as far as the system follows one
        if _names_env_file(os.path.basename(path)):
            return True
        if not os.path.islink(path):
            return False
        path = os.path.join(os.path.realpath(os.path.dirname(path)), os.readlink(path))
    return True


def _holds_env_file(folder: str, excluded: list[str]) -> bool:
    """Whether copying ``folder`` whole takes a .env file along: one is under it, by its own
    name or a link's, that no ``excluded`` name pattern leaves out. A folder that can't be
    read through may."""
    def left_out(name: str, is_folder: bool) -> bool:
        return any(fnmatch.fnmatchcase(name, pattern.rstrip("/"))
                   for pattern in excluded if is_folder or not pattern.endswith("/"))

    def unreadable(error: OSError) -> None:
        raise error

    if os.path.isfile(folder):    # -a or -r on one file sends just it
        return _leads_to_env_file(folder)
    seen = 0
    try:
        for root, folders, files in os.walk(folder, onerror=unreadable, followlinks=True):
            folders[:] = [name for name in folders if not left_out(name, True)]
            seen += len(folders) + len(files)
            if seen > _ENV_TREE_LIMIT:
                return True
            for name in files:
                if not left_out(name, False) and _leads_to_env_file(os.path.join(root, name)):
                    return True
    except OSError:
        return True
    return False


def _copy_holds_env_file(words: list[str], places: list[str]) -> bool:
    """Whether an rsync or scp run in any of ``places`` sends a folder holding a .env file
    to another host. A source or folder only the run knows may. Where an option may take
    the word after it (not in _RSYNC_FLAGS), every local word is taken for a source."""
    program = os.path.basename(words[0])
    valued, recursive = _ENV_TREE_COPIERS[program]
    operands, excluded, filtered, recurses, classified = [], [], False, False, True
    args = iter(words[1:])
    for word in args:
        if word == "--":
            operands.extend(args)
        elif not word.startswith("-") or word == "-":
            operands.append(word)
        else:
            recurses |= bool(recursive.match(word))
            if word.startswith("--"):
                option, equals, value = word.partition("=")
                if option in _RSYNC_VALUED:
                    value = value if equals else next(args, "")
                    if option == "--exclude":
                        excluded.append(value)
                elif not equals and option not in _RSYNC_FLAGS and not option.startswith("--no-"):
                    classified = False
                filtered |= option in ("--include", "--include-from", "--filter")
            else:    # -avze ssh: the first letter taking a value ends the cluster
                at = next((n for n, letter in enumerate(word[1:], 1) if letter in valued), None)
                if at == len(word) - 1:
                    next(args, "")
                filtered |= at is not None and word[at] == "f"

    def remote(word: str) -> bool:
        if pathkeys.windows() and re.match(r"[A-Za-z]:[\\/]", word):
            return False
        return bool(re.match(r"[^/]*:", word)) or "$" in word or "`" in word

    pushes = len(operands) > 1 and (remote(operands[-1]) if classified else any(map(remote, operands)))
    if not recurses or not pushes:
        return False
    # A filter may put back what an --exclude names, so none is credited beside one.
    excluded = [] if filtered or not classified else excluded
    for source in operands[:-1] if classified else operands:
        if any(c in source for c in "$`*?["):
            return True
        if remote(source):
            continue
        if not places or any(_holds_env_file(os.path.join(place, source), excluded) for place in places):
            return True
    return False


def _sends_env_folder(req: Request) -> bool:
    """Whether a recursive rsync or scp in ``req``'s command takes a .env file it never names."""
    if not any(program in re.sub(r"[\"'\\]", "", req.command) for program in _ENV_TREE_COPIERS):
        return False
    parts = shell_parts(req)
    for program in _ENV_TREE_COPIERS:
        if parts is None:    # where it runs is unknown with what it runs
            runs = [(words, []) for words in _program_invocations(req.command, program, loose=True)]
        else:
            runs = [(words, [part.cwd] if part.cwd is not None else part.places)
                    for part in parts
                    for words in _program_invocations(shlex.join(part.words), program, loose=True)]
        if any(_copy_holds_env_file(words, places) for words, places in runs):
            return True
    return False


def _sends_env_file(req: Request) -> bool:
    if req.kind != "bash" or not req.command:
        return False
    return "." in req.command and _env_upload(req.command)[0] or _sends_env_folder(req)


# -- storage ----------------------------------------------------------------------------------


def store_path() -> Path:
    return brindle_home() / FILE


def repo_rules_path(repo_root: str) -> Path:
    return config_root(repo_root) / CONFIG_DIR / FILE


def repo_rules(repo_root: str) -> list[Rule]:
    """The repo's own rules: only denies (a repo may narrow, never broaden)."""
    try:
        data = json.loads(repo_rules_path(repo_root).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    rows = data.get("rules") if isinstance(data, dict) else None
    out, unsupported = [], []
    for row in rows if isinstance(rows, list) else []:
        rule = Rule.from_dict(row, source="repo")
        if rule and rule.decision == "deny":
            out.append(rule)
        elif rule is None:
            unsupported.append(row)
    return [*out, *Store(unsupported_rules=unsupported).blocking_rules]


@dataclass
class Store:
    rules: list[Rule] = field(default_factory=list)
    # pattern id -> {"kind", "match", "count", "last"}: approvals the person gave
    approvals: dict[str, dict] = field(default_factory=dict)
    # The preset the rules were seeded from (PRESETS), and what no rule covers (UNMATCHED).
    preset: str | None = None
    unmatched: str = "ask"
    # The person's saved allow and deny decisions from the Inbox.
    saved: list[SavedAction] = field(default_factory=list)
    # The asks of the last PROMPT_WINDOW seconds: [{"rule": rule id or "unmatched", "ts"}].
    prompts: list[dict] = field(default_factory=list)
    # What brindle put in agy's settings.json (brindle.antigravity.sync_permissions):
    # {"allow": [...], "deny": [...]}, only entries brindle added itself, and the
    # containers it created ("file", "permissions", "permissions.allow", ...).
    agy_managed: dict[str, list] = field(default_factory=dict)
    agy_created: list[str] = field(default_factory=list)
    # repo root -> its `checks`, for each repo whose agy workers run with the
    # policy on: what the mirror covers.
    agy_repos: dict[str, list] = field(default_factory=dict)
    # The Codex hook the person trusted (brindle.codex_hook), per Codex config
    # home (its resolved path): command, key, hash, definition.
    codex_hook: dict[str, dict[str, str]] = field(default_factory=dict)
    # Rule rows this engine can't read, kept verbatim across writes (see blocking_rules).
    unsupported_rules: list = field(default_factory=list)
    # Top-level keys this engine doesn't know (a 0.4.7 store's "remembered", say), kept as they are.
    extra: dict = field(default_factory=dict)
    # The capability groups' baselines (brindle.permission_groups); none: ``unmatched`` for every group.
    groups: dict[str, dict] = field(default_factory=dict)
    unsupported_version: bool = False   # written by a newer engine: read fail-closed, never rewritten
    # root agent id -> its session preset (SESSION_PRESETS): written only by the session start an
    # accepted work request makes (service.sessions.start), before its first process starts.
    session_presets: dict[str, str] = field(default_factory=dict)
    # The sessions among those that may write files in their worktree (the request's allow.write_files).
    session_writes: list[str] = field(default_factory=list)

    @property
    def blocking_rules(self) -> list[Rule]:
        """Policy this engine can't read can't silently defer to an allow. An
        unreadable rule row may narrow its rule in a way that can't be
        evaluated: it denies its whole kind until a capable engine reads it
        (an allow it can't read just doesn't apply); a newer store denies
        every kind. Runtime only: never saved in place of the rows."""
        kinds = set(KINDS) if self.unsupported_version else set()
        for row in self.unsupported_rules:
            kind = row.get("kind") if isinstance(row, dict) else None
            if isinstance(row, dict) and row.get("decision") == "allow" and kind in KINDS:
                continue
            kinds.update((kind,) if kind in KINDS else KINDS)
        return [Rule(kind, "*", "glob", "deny", "preset", id=f"d-store-unsupported-{kind}")
                for kind in KINDS if kind in kinds]

    def to_json(self) -> str:
        if self.unsupported_version:
            raise ValueError("permissions.json was written by a newer brindle; edit it with that version")
        data: dict = {**self.extra, "version": STORE_VERSION, "preset": self.preset, "unmatched": self.unmatched,
                      "rules": [*(r.to_dict() for r in self.rules), *self.unsupported_rules],
                      "approvals": self.approvals}
        if self.saved:
            data["saved"] = [s.to_dict() for s in self.saved]
        if self.prompts:
            data["prompts"] = self.prompts
        for name in ("groups", "agy_managed", "agy_created", "agy_repos", "codex_hook", "session_presets",
                     "session_writes"):
            if getattr(self, name):
                data[name] = getattr(self, name)
        return json.dumps(data, indent=2) + "\n"

    def rule(self, id_: str) -> Rule | None:
        return next((r for r in self.rules if r.id == id_), None)

    def saved_action(self, id_: str) -> SavedAction | None:
        return next((s for s in self.saved if s.id == id_), None)

    def live_saved(self, now: float | None = None) -> list[SavedAction]:
        """The saved actions that still apply (expired ones stay listed, to edit or delete)."""
        return [s for s in self.saved if not s.expired(now)]


def seed_preset(store: Store, name: str) -> Store:
    """Seed ``store`` from preset ``name``: its rules replace the preset-sourced
    ones (the person's own and learned rules stay), and its unmatched setting
    and name are recorded, and its capability group baselines."""
    from brindle import permission_groups

    kept = [r for r in store.rules if r.source != "preset"]
    ids = {r.id for r in kept}    # a seeded rule the person edited keeps their version
    store.rules = [*(r for r in preset_rules(name) if r.id not in ids), *kept]
    store.preset, store.unmatched = name, preset_unmatched(name)
    store.groups = permission_groups.preset_groups(name)
    return store


def _write_store(path: Path, store: Store) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    # The store is policy (what may run without asking, the trusted Codex hook): a file only this
    # user may change, so on Windows it is made with an ACL of this user's alone, not its folder's.
    private_file.write_text(path, store.to_json())


# The 0.4.7 engine's permission editor presets, by the rule each seeded per
# kind (a "*" glob rule scoped to one repo), and the preset each becomes.
EDITOR_PRESETS: dict[str, tuple[dict[str, str], str]] = {
    "strict": ({kind: "ask" for kind in KINDS}, "secure"),
    "balanced": ({**{kind: "ask" for kind in KINDS}, "read": "allow", "write": "allow", "edit": "allow"},
                 "standard"),
    "lenient": ({**{kind: "allow" for kind in KINDS}, "mcp": "ask", "other": "ask"}, "permissive"),
}
V2_PRESET = "autonomous"    # a 0.4.7 store whose editor chose no preset
# A 0.4.7 remembered push's scope level -> (saved action level, scope value).
V2_PUSH_LEVELS = {"branch": ("destination", "general"), "remote": ("remote", "remote"),
                  "repo": ("repository", "repository"), "all": ("all", "all")}
STORE_KEYS = ("version", "preset", "unmatched", "rules", "approvals", "saved", "prompts", "agy_managed",
              "agy_created", "agy_repos", "codex_hook", "groups", "session_presets", "session_writes")


def _editor_preset(rules: list[Rule]) -> tuple[str | None, set[str]]:
    """The preset a 0.4.7 store's editor chose, as one of PRESETS (the
    strictest, when repos chose differently; None for none), and the ids of
    the rules it seeded."""
    by_repo: dict[str, dict[str, Rule]] = {}
    for r in rules:
        if r.repo_root and r.match == "*" and r.match_type == "glob" and not r.exclusions and r.expires is None:
            by_repo.setdefault(r.repo_root, {})[r.kind] = r
    chosen, seeded = [], set()
    for kinds in by_repo.values():
        for shape, preset in EDITOR_PRESETS.values():
            if {k: r.decision for k, r in kinds.items()} == shape:
                chosen.append(preset)
                seeded.update(r.id for r in kinds.values())
    order = ("secure", "standard", "permissive")
    return (min(chosen, key=order.index) if chosen else None), seeded


def _v2_saved(record: dict, now: float) -> SavedAction | None:
    """A 0.4.7 remembered permission (a lifted push, or a .env read) as a
    saved allow with the same reach, expiry and remaining uses, bound to
    what it was (the approving owner, the repo's git directory, a push's
    remote URL); None for one that has expired, is used up, or that this
    engine can't express."""
    scope = record.get("scope") if isinstance(record.get("scope"), dict) else {}
    life = record.get("lifetime") or ("time" if "expires_at" in record else "forever")
    expires = _number(record.get("expires_at"))
    created = _number(record.get("created")) or now
    repo = record.get("repo_root") if isinstance(record.get("repo_root"), str) else None
    if life not in LIVES or life == "time" and (expires is None or expires <= now):
        return None
    uses = None
    if "max_uses" in record:
        budget, spent = record.get("max_uses"), record.get("uses_spent", 0)
        if type(budget) is not int or type(spent) is not int or spent >= budget:
            return None
        uses = budget - spent
    if not isinstance(record.get("owner"), str):
        return None
    binding = {"owner": record["owner"], **{k: scope[k] for k in ("git_dir", "url") if isinstance(scope.get(k), str)}}
    session = record.get("session", {}).get("id") if isinstance(record.get("session"), dict) else None
    if life == "session" and not isinstance(session, str):
        return None
    if record.get("action") == "git-push":
        level, value = V2_PUSH_LEVELS.get(record.get("scope_level") or "branch", (None, None))
        remote, ref = scope.get("remote"), scope.get("ref")
        if level is None or level in ("destination", "remote") and not (isinstance(remote, str) and "url" in binding):
            return None
        if level != "all" and "git_dir" not in binding:
            return None
        if level == "destination":
            if not isinstance(ref, str) or not ref.startswith("refs/heads/"):
                return None
            pattern = f"*{PUSH_ARROW}{ref.removeprefix('refs/heads/')}{PUSH_AT}{remote}"
        else:
            pattern = f"*{PUSH_ARROW}*{PUSH_AT}{remote if level == 'remote' else '*'}"
        kind = "push"
    elif record.get("action") == "env" and isinstance(scope.get("path"), str):
        level, value, kind = None, "exact", "read"
        path = scope["path"]
        pattern = (os.path.relpath(path, repo) if repo and os.path.isabs(path) and _inside(path, repo)
                   else path)
    else:
        return None
    id_ = record.get("id") if isinstance(record.get("id"), str) and record.get("id") else "s-" + secrets.token_hex(6)
    return SavedAction(id_, kind, pattern, "allow", value, level, {}, life,
                       (expires - created) / 60 if life == "time" else None, expires if life == "time" else None,
                       session, None if level == "all" else repo, created, "saved in brindle 0.4.7", binding, uses)


def _migrate(store: Store, data: dict) -> None:
    """Seed a store from before presets. Version 1 (built-in rules outside
    the store, the person's command allows written with source "user")
    amounted to MIGRATED_PRESET. Version 2 (brindle 0.4.7): its editor's
    preset becomes ours (EDITOR_PRESETS; V2_PRESET when it chose none), its
    other rules stay the person's and its remembered permissions become
    saved actions. Nothing it held is deleted: its rows stay in the file
    (``v2_rules``, and ``remembered`` as it was)."""
    name = MIGRATED_PRESET
    if data.get("version") == 2:
        chosen, seeded = _editor_preset(store.rules)
        name = chosen or V2_PRESET
        store.rules = [r for r in store.rules if r.id not in seeded]
        now = time.time()
        rows = data.get("remembered") if isinstance(data.get("remembered"), list) else []
        known = {s.id for s in store.saved}
        store.saved += [s for s in (_v2_saved(r, now) for r in rows if isinstance(r, dict))
                        if s and s.id not in known]
        store.extra.setdefault("v2_rules", data.get("rules") or [])
    seed = {(r.kind, r.match, r.match_type, r.decision) for r in preset_rules(name)}
    store.rules = [r for r in store.rules if (r.kind, r.match, r.match_type, r.decision) not in seed]
    seed_preset(store, name)


def _valid_session_presets(data: dict) -> bool:
    presets = data.get("session_presets", {})
    return isinstance(presets, dict) and all(isinstance(name, str) for name in presets.values())


def session_preset_absent(session: str) -> bool:
    """Only confirmed absence warrants stopping a session. Read the file without
    writing it or substituting load_store's fallback for a failed read.
    Authorization still requires a positive session_preset lookup."""
    try:
        data = json.loads(store_path().read_text(encoding="utf-8"))
    except FileNotFoundError:
        return True
    except (OSError, ValueError):
        return False
    if not isinstance(data, dict) or not _valid_session_presets(data):
        return False
    try:
        store = _decode_store(data)
    except (TypeError, ValueError, OverflowError, AttributeError):
        return False
    return not store.unsupported_version and session not in store.session_presets


def load_store() -> Store:
    """The person's store. A new one is seeded from DEFAULT_PRESET; one from
    before presets is migrated (_migrate), keeping its user and learned
    rules, approvals and the provider records. One a newer engine wrote is
    read fail-closed (Store.blocking_rules) and never rewritten."""
    path = store_path()
    if not path.exists():
        store = seed_preset(Store(), DEFAULT_PRESET)
        try:
            _write_store(path, store)
        except OSError:
            pass
        return store
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return Store()
    if not isinstance(data, dict):
        return Store()
    store = _decode_store(data)
    # Don't turn an unreadable preset record into a confirmed deletion on disk.
    if "preset" not in data and not store.unsupported_version and _valid_session_presets(data):
        try:
            _write_store(path, store)
        except OSError:
            pass
    return store


def _decode_store(data: dict) -> Store:
    """Decode and migrate in memory. Only load_store persists a migration."""
    version = data.get("version", 1)
    if type(version) is not int or not 1 <= version <= STORE_VERSION:
        return Store(unsupported_version=True, unmatched="deny")
    legacy = "preset" not in data
    rules, unsupported = [], []
    for row in data.get("rules") or []:
        rule = Rule.from_dict(row)
        if rule is None:
            unsupported.append(row)
        elif rule.source in STORE_SOURCES and not (legacy and rule.source == "preset"):
            rules.append(rule)
    approvals = data.get("approvals")
    approvals = {k: v for k, v in approvals.items() if isinstance(v, dict)} if isinstance(approvals, dict) else {}
    saved = [s for s in (SavedAction.from_dict(d) for d in data.get("saved") or [] if isinstance(d, dict)) if s]
    now = time.time()
    prompts = [p for p in data.get("prompts") or [] if isinstance(p, dict) and isinstance(p.get("rule"), str)
               and _number(p.get("ts")) is not None and now - p["ts"] < PROMPT_WINDOW]
    preset = data.get("preset") if data.get("preset") in PRESETS else None
    unmatched = data.get("unmatched") if data.get("unmatched") in UNMATCHED else "ask"

    def strings(value: object) -> list[str]:
        return [v for v in value if isinstance(v, str)] if isinstance(value, list) else []

    managed = data.get("agy_managed")
    managed = {k: strings(v) for k, v in managed.items() if k in ("allow", "deny")} if isinstance(managed, dict) else {}
    repos = data.get("agy_repos")
    repos = {k: strings(v) for k, v in repos.items()} if isinstance(repos, dict) else {}
    codex = data.get("codex_hook") if isinstance(data.get("codex_hook"), dict) else {}
    if isinstance(codex.get("command"), str):
        # One record from before trust was kept per home: it was the person's own Codex home's.
        from brindle import provider_homes

        codex = {os.path.realpath(provider_homes.source("codex")): codex}
    codex = {home: {k: v for k, v in rec.items() if isinstance(v, str)}
             for home, rec in codex.items() if isinstance(rec, dict)}
    from brindle import permission_groups

    groups = permission_groups.normalized(data["groups"], unmatched, preset) if data.get("groups") else {}
    presets = data.get("session_presets") if isinstance(data.get("session_presets"), dict) else {}
    store = Store(rules, approvals, preset, unmatched, saved, prompts, managed, strings(data.get("agy_created")),
                  repos, codex, unsupported, {k: v for k, v in data.items() if k not in STORE_KEYS}, groups,
                  session_presets={k: v for k, v in presets.items() if isinstance(k, str) and isinstance(v, str)},
                  session_writes=strings(data.get("session_writes")))
    if legacy:
        _migrate(store, data)
    return store


@contextmanager
def editing() -> Iterator[Store]:
    """Load, let the caller change, and write back the user's store, under a
    lock so concurrent hooks don't lose each other's writes."""
    from brindle import filelock

    path = store_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path.with_suffix(".lock"), "a") as lock:
        filelock.acquire(lock)
        store = load_store()
        yield store
        _write_store(path, store)


def make_rule(kind: str, match: str, decision: str, match_type: str = "exact", source: str = "user", *,
              limits: dict | None = None, expires: float | None = None, exclusions: list[Rule] | None = None,
              label: str = "", id_: str = "") -> Rule:
    """A validated rule (ValueError otherwise). A ``push`` rule's match is
    ``"<source> → <destination>"``; an ask rule may carry ``limits``."""
    if kind not in KINDS:
        raise ValueError(f"unknown kind {kind!r}: one of {', '.join(KINDS)}")
    if match_type not in (*MATCH_TYPES, *BUILTIN_MATCHERS):
        raise ValueError(f"unknown match type {match_type!r}: one of {', '.join((*MATCH_TYPES, *BUILTIN_MATCHERS))}")
    if decision not in DECISIONS:
        raise ValueError("decision must be allow, deny or ask")
    if not match:
        raise ValueError("empty match")
    if match_type == "push" and push_pattern(match) is None:
        raise ValueError(f"a push rule's match is '<source>{PUSH_ARROW}<destination>'")
    if source not in STORE_SOURCES:
        raise ValueError(f"source must be one of {', '.join(STORE_SOURCES)}")
    if limits is not None and decision == "ask" and clean_limits(limits) is None:
        raise ValueError("limits need a positive 'minutes' for life 'time'")
    if expires is not None and expires <= time.time():
        raise ValueError("expires is already past")
    return Rule(kind, match, match_type, decision, source, time.time(), id_,
                clean_limits(limits) if decision == "ask" else None, expires, tuple(exclusions or ()), label)


def add_rule(kind: str, match: str, decision: str, match_type: str = "exact",
             source: str = "user", **extra) -> Rule:
    """Add a rule to the store (replacing one with the same id). ``extra``: make_rule's keyword arguments."""
    rule = make_rule(kind, match, decision, match_type, source, **extra)
    with editing() as store:
        store.rules = [r for r in store.rules if r.id != rule.id] + [rule]
    return rule


def update_rule(id_: str, **changes) -> Rule | None:
    """Change rule ``id_`` (any of make_rule's fields); the new rule, which
    keeps the id, or None when there is no such rule. ValueError when the
    result isn't a valid rule."""
    with editing() as store:
        old = store.rule(id_)
        if old is None:
            return None
        fields = dict(kind=old.kind, match=old.match, match_type=old.match_type, decision=old.decision,
                      source=old.source, limits=old.limits, expires=old.expires, exclusions=list(old.exclusions),
                      label=old.label)
        fields.update(changes)
        source = fields.pop("source")
        if source == "preset":
            source = "user"     # edited: the person's now
        rule = make_rule(fields.pop("kind"), fields.pop("match"), fields.pop("decision"), fields.pop("match_type"),
                         source, id_=id_, **fields)
        rule = replace(rule, created=old.created or rule.created, repo_root=old.repo_root)   # never broadened
        store.rules = [rule if r.id == id_ else r for r in store.rules]
    return rule


def add_exclusion(id_: str, kind: str, match: str, match_type: str = "exact") -> Rule | None:
    """Except requests ``match`` covers from rule ``id_`` (a deny's exception);
    the changed rule, or None for no such rule."""
    exception = make_rule(kind, match, "deny", match_type)
    with editing() as store:
        old = store.rule(id_)
        if old is None:
            return None
        rule = replace(old, exclusions=(*old.exclusions, exception))
        store.rules = [rule if r.id == id_ else r for r in store.rules]
    return rule


def forget(id_: str) -> str | None:
    """Remove rule ``id_`` (whatever seeded it), or the approval count behind
    suggestion ``id_``; what was removed, or None if neither exists."""
    with editing() as store:
        found = store.rule(id_)
        store.rules = [r for r in store.rules if r.id != id_]
        approval = store.approvals.pop(id_, None)
    if found:
        return f"{found.decision} {found.describe()} ({found.source})"
    if approval:
        return f"approvals of {approval.get('kind')} {approval.get('match')!r}"
    return None


def reset() -> None:
    """Back to the preset's seed: no user or learned rules, saved actions or
    approval counts."""
    with editing() as store:
        store.rules, store.approvals, store.saved = [], {}, []
        seed_preset(store, store.preset or DEFAULT_PRESET)


def apply_preset(name: str) -> Store:
    """Seed the store from preset ``name`` (ValueError for an unknown one),
    keeping the person's own and learned rules and saved actions."""
    if name not in PRESETS:
        raise ValueError(f"unknown preset {name!r}: one of {', '.join(PRESETS)}")
    with editing() as store:
        seed_preset(store, name)
    return store


def choose_preset(name: str) -> Store:
    """The person picks preset ``name`` (the app, ``brindle permissions preset``):
    apply_preset, and the policy goes on with it, since a preset does nothing
    otherwise. A ``permission_policy`` the person set stays: their "off" is theirs
    to turn on. A repo's own setting still wins in that repo (load_repo_config),
    and an org's controls still come first wherever the policy is on. Taking the
    recommended default isn't choosing the switch itself, so it only sets the
    default (see config.POLICY_DEFAULT_KEY); another preset is."""
    from brindle import config

    store = apply_preset(name)
    if "permission_policy" not in config.user_settings():
        if name == DEFAULT_PRESET:
            config.set_user(config.POLICY_DEFAULT_KEY, "on")
        else:
            config.set_user("permission_policy", "on")
    return store


def set_unmatched(value: str) -> None:
    """What no rule covers does: every capability group's baseline too
    (their subcategories' own answers stay)."""
    if value not in UNMATCHED:
        raise ValueError(f"unmatched must be one of {', '.join(UNMATCHED)}")
    with editing() as store:
        store.unmatched = value
        for entry in store.groups.values():
            entry["baseline"] = value


def set_groups(changes: dict) -> Store:
    """Change capability group baselines and subcategory answers
    (permission_groups.merged; ValueError for what it doesn't know)."""
    from brindle import permission_groups

    with editing() as store:
        store.groups = permission_groups.merged(effective_groups(store), changes)
    return store


def effective_groups(store: Store) -> dict[str, dict]:
    """The store's capability group table, its unmatched setting for every group when it has none."""
    from brindle import permission_groups

    return store.groups or permission_groups.table(store.unmatched)


# -- saved actions ------------------------------------------------------------------------------


def _stamp(action: SavedAction, now: float | None = None) -> SavedAction:
    """A timed action's expiry, from now (ValueError without positive minutes)."""
    now = time.time() if now is None else now
    if action.life == "time":
        if action.minutes is None or action.minutes <= 0:
            raise ValueError("a timed saved action needs positive minutes")
        action.expires = now + action.minutes * 60
    else:
        action.minutes = action.expires = None
    if action.life != "session":
        action.session = None
    if action.life == "session" and not action.session:
        raise ValueError("a saved action for this session needs the session")
    return action


def save_action(kind: str, pattern: str, decision: str, *, scope: str = "exact", level: str | None = None,
                request: dict | None = None, life: str = "forever", minutes: float | None = None,
                session: str | None = None, repo: str | None = None, note: str = "") -> SavedAction:
    """Save an allow or deny decision (ValueError when it isn't a valid one)."""
    if kind not in (*KINDS, "push"):
        raise ValueError(f"unknown kind {kind!r}")
    if decision not in ("allow", "deny"):
        raise ValueError("decision must be allow or deny")
    if life not in LIVES:
        raise ValueError(f"life must be one of {', '.join(LIVES)}")
    if not pattern:
        raise ValueError("empty pattern")
    if level is not None and level not in LEVELS:
        raise ValueError(f"level must be one of {', '.join(LEVELS)}")
    action = _stamp(SavedAction(secrets.token_hex(4), kind, pattern, decision, scope, level, dict(request or {}),
                                life, minutes, None, session, repo, time.time(), note))
    with editing() as store:
        store.saved.append(action)
    return action


def save_once(req: Request) -> SavedAction:
    """A terminal answer to one exact request, including its agent and cwd.

    Like an Inbox answer, it settles an ask once; policy denies still win.
    Write its binding and use budget together, never an unbounded grant.
    """
    from brindle import permission_grants

    action = SavedAction(secrets.token_hex(4), permission_grants.grant_kind(req),
                         permission_grants.ask_key(req), "allow", request=req.to_dict(),
                         repo=req.repo_root, created=time.time(), uses_left=1,
                         binding={"request": request_digest(json.dumps(req.to_dict(), sort_keys=True), None)})
    with editing() as store:
        store.saved.append(action)
    return action


def update_saved_action(id_: str, **changes) -> SavedAction | None:
    """Change saved action ``id_`` (pattern, scope, level, decision, life,
    minutes, note ...); a timed one's expiry restarts now. None for no such action."""
    with editing() as store:
        old = store.saved_action(id_)
        if old is None:
            return None
        data = {**old.to_dict(), **changes, "id": id_}
        new = SavedAction.from_dict(data)
        if new is None or new.decision not in ("allow", "deny") or new.life not in LIVES:
            raise ValueError("not a valid saved action")
        if new.level is not None and new.level not in LEVELS:
            raise ValueError(f"level must be one of {', '.join(LEVELS)}")
        new.created = old.created
        _stamp(new)
        store.saved = [new if s.id == id_ else s for s in store.saved]
    return new


def spend_saved_use(id_: str) -> bool:
    """Spend one use of saved action ``id_``'s budget; whether one was left."""
    with editing() as store:
        action = store.saved_action(id_)
        if action is None or action.uses_left is None or action.uses_left <= 0:
            return action is not None and action.uses_left is None
        action.uses_left -= 1
    return True


def delete_saved_action(id_: str) -> SavedAction | None:
    with editing() as store:
        found = store.saved_action(id_)
        store.saved = [s for s in store.saved if s.id != id_]
    return found


# -- prompt counts ------------------------------------------------------------------------------


def note_prompt(decision: Decision) -> None:
    """An ask reached a person: count it against the rule that asked (or
    "unmatched"), for the last PROMPT_WINDOW seconds. Never raises."""
    if decision.decision != "ask":
        return
    try:
        with editing() as store:
            now = time.time()
            store.prompts = [p for p in store.prompts if now - p["ts"] < PROMPT_WINDOW]
            store.prompts.append({"rule": decision.rule.id if decision.rule else "unmatched", "ts": now})
    except Exception:  # noqa: BLE001 - a count is a side record
        pass


def prompt_counts(store: Store | None = None, now: float | None = None) -> dict[str, int]:
    """Asks per rule id ("unmatched" for none) over the last PROMPT_WINDOW seconds."""
    store = store or load_store()
    now = time.time() if now is None else now
    out: dict[str, int] = {}
    for p in store.prompts:
        if now - p["ts"] < PROMPT_WINDOW:
            out[p["rule"]] = out.get(p["rule"], 0) + 1
    return out


# -- learning ---------------------------------------------------------------------------------


def learnable_pattern(req: Request) -> tuple[str, str] | None:
    """The exact (kind, match) an approval of ``req`` counts toward, or None
    when an allow rule for it could never apply."""
    if req.kind == "bash":
        argv = simple_argv(req.command)
        return ("bash", " ".join(argv)) if argv and req.command.strip() == " ".join(argv) else None
    if req.kind in PATH_KINDS:
        if not req.path:
            return None
        real = _realpath(req.path)
        for root in session_roots(req):
            rel = _inside(real, root)
            if rel:
                return req.kind, rel
        return req.kind, real
    if req.kind == "fetch":
        return ("fetch", req.url) if req.url else None
    return (req.kind, req.tool) if req.tool else None


def record_approval(req: Request) -> str | None:
    """Count the person's approval of ``req``; the pattern's id, if any."""
    pattern = learnable_pattern(req)
    if pattern is None:
        return None
    kind, match = pattern
    pid = rule_id(kind, "exact", match, "allow")
    with editing() as store:
        entry = store.approvals.get(pid) or {"kind": kind, "match": match, "count": 0}
        entry["count"] = int(entry.get("count", 0)) + 1
        entry["last"] = time.time()
        store.approvals[pid] = entry
    return pid


@dataclass(frozen=True)
class Suggestion:
    id: str
    kind: str
    match: str
    count: int


def suggestions(store: Store | None = None) -> list[Suggestion]:
    """Patterns approved at least SUGGEST_AFTER times that no rule covers yet."""
    store = store or load_store()
    have = {r.id for r in store.rules}
    out = []
    for pid, e in store.approvals.items():
        if pid in have or int(e.get("count", 0)) < SUGGEST_AFTER:
            continue
        if e.get("kind") in KINDS and e.get("match"):
            out.append(Suggestion(pid, str(e["kind"]), str(e["match"]), int(e["count"])))
    return sorted(out, key=lambda s: (-s.count, s.kind, s.match))


def accept(id_: str) -> Rule | None:
    """Turn suggestion ``id_`` into a learned allow rule."""
    s = next((s for s in suggestions() if s.id == id_), None)
    if s is None:
        return None
    return add_rule(s.kind, s.match, "allow", "exact", source="learned")


# -- mirroring into agy's own settings ---------------------------------------------------------
#
# agy ignores a hook's allow, so the allow rules that agy's rule syntax can say
# exactly (or more narrowly) are copied into its settings; denies too, as a
# second line behind the hook. Anything agy can't say without widening an
# allow is left out (the tracked-files read rule, globs, URLs).

_AGY_SIMPLE_CHARS = "[A-Za-z0-9_\\-./:=@%+, ]"


def _re_literal(text: str) -> str:
    """``text`` as an RE2 literal (escaping only what RE2 treats specially)."""
    return re.sub(r"([\\.+*?()|\[\]{}^$])", r"\\\1", text)


def _agy_path(match: str) -> str:
    return os.path.expanduser(match)


def _agy_entry(rule: Rule) -> str | None:
    """``rule`` in agy's syntax, or None when agy can't express it safely
    (an ask rule never: agy has no "ask" entry, and the hook asks for it)."""
    if rule.decision == "ask" or rule.exclusions or rule.expired():
        return None
    allow = rule.decision == "allow"
    if rule.kind == "bash":
        if rule.match_type == "exact":
            if allow and simple_argv(rule.match) is None:
                return None  # brindle itself never allows it
            return f"command(regex:^{_re_literal(rule.match.strip())}$)"
        if rule.match_type == "prefix":
            if allow:
                # Only what brindle would allow: the prefix, then simple characters.
                if not SIMPLE_COMMAND.fullmatch(rule.match):
                    return None
                return f"command(regex:^{_re_literal(rule.match)}{_AGY_SIMPLE_CHARS}*$)"
            return f"command(regex:^{_re_literal(rule.match)})"
        if rule.match_type == "glob" and not allow and not re.search(r"[\[\]]", rule.match):
            body = "".join(".*" if c == "*" else "." if c == "?" else _re_literal(c) for c in rule.match)
            return f"command(regex:^{body}$)"
        return None
    if rule.kind in PATH_KINDS:
        verb = "read_file" if rule.kind == "read" else "write_file"
        if rule.match_type == "exact":
            return f"{verb}({_agy_path(rule.match)})"
        if rule.match_type == "prefix" and rule.match.endswith("/"):
            return f"{verb}({_agy_path(rule.match)})"  # a folder: agy's is recursive too
        if rule.match_type == "glob" and not allow:
            # "<path>*" or "<dir>/*" with no other wildcard: agy's path rule
            # covers the path (or folder) itself, which is narrower; fine for a
            # deny the hook enforces anyway.
            stem = rule.match.rstrip("*")
            if stem and stem != rule.match and not re.search(r"[*?\[]", stem) and not stem.startswith("*"):
                path = _agy_path(stem)
                if os.path.isabs(path):
                    return f"{verb}({path.rstrip('/') or '/'})"
        return None
    if rule.kind == "mcp" and rule.match.startswith("mcp__"):
        parts = rule.match[len("mcp__"):].split("__", 1)
        if rule.match_type == "exact" and len(parts) == 2 and all(parts):
            return f"mcp({parts[0]}/{parts[1]})"
        if rule.match_type == "prefix" and len(parts) == 2 and parts[0] and not parts[1]:
            return f"mcp({parts[0]}/*)"
        return None
    return None


def _literal_prefix(rule: Rule) -> str | None:
    """What every request a rule matches starts with, if that can be said:
    the whole match for exact and prefix rules, a glob's text before its
    first wildcard. None for a named matcher (anything may match)."""
    if rule.match_type in ("exact", "prefix"):
        return rule.match
    if rule.match_type == "glob":
        return re.split(r"[*?\[]", rule.match, 1)[0]
    return None


def _may_overlap(ask: Rule, allow: Rule) -> bool:
    """Whether a request could fit both ``ask`` and ``allow`` (same kind), so
    that mirroring the allow into a provider's own settings would let it run
    where the hook asks. Errs toward overlap."""
    if ask.kind != allow.kind:
        return False
    if ask.match_type == "push":
        head = _literal_prefix(allow)
        if head is None:
            return False    # a named matcher (read-only git, checks, pipelines): never a push
        head = head.strip()
        return "git".startswith(head) or head.startswith("git")
    a, b = _literal_prefix(ask), _literal_prefix(allow)
    if a is None or b is None:
        return True
    return a.startswith(b) or b.startswith(a)


def mirror_agy(rules: list[Rule], checks: list[str]) -> dict[str, list[str]]:
    """The agy settings entries for ``rules`` (the built-in ones expanded:
    the read-only git commands as exact commands, git push as a deny), as
    {"allow": [...], "deny": [...]}. A repo's ``checks`` aren't mirrored:
    agy's settings apply to every project, and a check runs whatever that
    repo defines, so it's allowed only for brindle workers in that repo."""
    out: dict[str, list[str]] = {"allow": [], "deny": []}
    asks = [r for r in rules if r.decision == "ask" and not r.expired()]

    def add(decision: str, entry: str | None) -> None:
        if entry and entry not in out[decision]:
            out[decision].append(entry)

    for rule in rules:
        if rule.decision == "ask" or rule.exclusions or rule.expired() or rule.repo_root:
            continue  # only the hook can ask, weigh an exception, or tell one repo from another
        if rule.decision == "allow" and any(_may_overlap(ask, rule) for ask in asks):
            continue  # agy would run it on the allow where the hook asks; left to the hook
        if rule.match_type == "check":
            continue
        elif rule.match_type == "git-readonly" and rule.decision == "allow":
            for sub in READONLY_GIT:
                add("allow", f"command(regex:^git {sub}$)")
        elif rule.match_type == "git-push" and rule.decision == "deny":
            add("deny", "command(git push)")
        elif rule.match_type == "push" and rule.decision == "deny" and push_pattern(rule.match) == ("*", "*", "*"):
            add("deny", "command(git push)")
        elif rule.match_type in BUILTIN_MATCHERS:
            continue  # tracked files, force flags, pipelines, branches: only the hook can tell
        else:
            add(rule.decision, _agy_entry(rule))
    return out


def profile_agy_entries(spec: str) -> list[str]:
    """One ``allowed_tools`` entry in agy's settings syntax, no wider than
    ``profile_bash_allows`` (a prefix takes only simple characters after
    it), or [] when agy can't say it."""
    return [e for e in (_agy_entry(rule) for rule in _profile_bash(spec)) if e]
