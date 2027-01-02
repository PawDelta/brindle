"""Agent profiles: markdown files with a small frontmatter header.

    ---
    name: developer
    description: Implements a well-scoped coding task
    provider: claude
    ---
    You are a developer agent...

Lookup order: ``<repo>/.brindle/agents/``, ``~/.brindle/agents/``, the org's
library (brindle Team, ``brindle.pro.org_profiles``), then the built-in
profiles shipped with brindle. An org profile (or rule pack) its admins
*pinned* is looked up first: a repo or user file of that name is ignored, with
a warning.

A profile can build on another with ``extends: <profile>`` (one parent, found
by the same lookup order): the child's frontmatter fields override the
parent's, its ``rules`` packs add to the parent's, and its prompt is appended
to the parent's. ``rules: [pack, ...]`` names rule packs (``brindle.rule_packs``):
markdown files under ``.brindle/rules/``, ``~/.brindle/rules/`` or brindle's
built-ins whose text joins the agent's prompt and whose mechanical rules
(``deny_deps``, ``require_tests_for``, ``deny_patterns``,
``direct_spawn_allowed``) are checked against
the branch before it is reviewed or merged (``brindle.rule_checks``).

``write_scope``, ``read_scope`` and ``env_allow`` (lists of globs) are brindle
Pro guardrails: see ``brindle.guardrails`` for what enforces them and how far.
"""

from __future__ import annotations

import json
import logging
import re
import stat
from collections.abc import Iterable
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field, replace
from functools import lru_cache, wraps
from importlib import resources
from pathlib import Path

from brindle import model_names
from brindle.config import CONFIG_DIR, FileRevision, brindle_home, file_revision, read_at_revision, user_profiles_dir


log = logging.getLogger(__name__)

_request_reads: ContextVar[dict | None] = ContextVar("profile_request_reads", default=None)
_source_files: ContextVar[dict | None] = ContextVar("profile_source_files", default=None)


def _file_revision(path: Path):
    try:
        return file_revision(path)
    except (FileNotFoundError, NotADirectoryError):
        return None
    except OSError:
        return object()   # an unreadable revision cannot validate a cached result


@lru_cache(maxsize=256)
def _profile_text(path: Path, revision: FileRevision) -> str:
    text = read_at_revision(path, revision)
    if text is None:
        raise OSError("profile is not a regular file")
    return text


def _watch_file(path):
    files = _source_files.get()
    if files is not None and isinstance(path, Path) and path not in files:
        files[path] = _file_revision(path)


def _library_revision():
    if _org_entitled():
        from brindle.pro import org_profiles

        return org_profiles.library()
    return None


@contextmanager
def source_reads(repo_root: str):
    """Record source revisions during static launch preparation, including misses
    that could be replaced by higher-priority repo or user files."""
    files = {}
    directories = _search_dirs(repo_root), _rule_dirs(repo_root)
    library, builtins = _library_revision(), _frozen

    def unchanged():
        return (directories == (_search_dirs(repo_root), _rule_dirs(repo_root))
                and library is _library_revision() and builtins is _frozen
                and all(_file_revision(path) == revision for path, revision in files.items()))

    token = _source_files.set(files)
    try:
        with reading():
            yield unchanged
    finally:
        _source_files.reset(token)


@contextmanager
def reading(*, draft: tuple[str, str] | None = None, join: bool = False):
    """Share profile text and resolution within a read, never across requests.

    Routing and diagnostics visit the same profiles through config, policy,
    lint and display helpers. Reuse the files and profiles already read;
    the next read sees edits to profiles, connections and org settings.
    A (name, text) draft substitutes that definition only within this read.
    With ``join``, a read already open is kept (its draft included); without
    it, this one starts fresh whatever the caller holds.
    """
    if join and _request_reads.get() is not None:
        yield
        return
    token = _request_reads.set({"draft": draft} if draft else {})
    try:
        yield
    finally:
        _request_reads.reset(token)


@contextmanager
def reading_for_routing(*, join: bool = False):
    """One read of what judging a candidate looks at: the profiles
    (``reading``), the Pro entitlement they are looked up with
    (``license.reading``) and the window environment
    (``agents.reading_launch_environment``), ``join`` as for each."""
    from brindle import agents
    from brindle.pro import license

    with reading(join=join), license.reading(join=join), agents.reading_launch_environment(join=join):
        yield


def _request_cached(fn):
    @wraps(fn)
    def wrapped(*args, **kwargs):
        memo = _request_reads.get()
        if memo is None:
            return fn(*args, **kwargs)
        key = fn, args, tuple(sorted(kwargs.items()))
        if key not in memo:
            memo[key] = fn(*args, **kwargs)
        return memo[key]

    return wrapped


_BUILTIN_PACKAGES = ("brindle.builtin_agents", "brindle.builtin_rules")
# The built-in profiles and rule packs as freeze_builtins() read them, by
# package and then name (``security/backend``), for a long-lived process that
# must not see an upgrade replace those files under it. None: read the files.
_frozen: dict[str, dict[str, str]] | None = None


def _builtin_files(package: str):
    """(name, file) for each ``.md`` file under ``package``, the name being its
    path below it without ``.md``."""
    def walk(entry, prefix: str):
        for child in entry.iterdir():
            if child.is_dir():
                yield from walk(child, f"{prefix}{child.name}/")
            elif child.name.endswith(".md"):
                yield f"{prefix}{child.name[:-3]}", child

    return walk(resources.files(package), "")


def freeze_builtins() -> None:
    """Read every built-in profile and rule pack into memory, and serve them
    from there from now on (see brindle.upgrade)."""
    global _frozen
    _frozen = {package: {name: f.read_text(encoding="utf-8") for name, f in _builtin_files(package)}
               for package in _BUILTIN_PACKAGES}


def _builtin_text(package: str, name: str) -> str | None:
    if _frozen is not None:
        return _frozen[package].get(name)
    *dirs, last = name.split("/")
    f = resources.files(package).joinpath(*dirs, f"{last}.md")
    _watch_file(f)
    return f.read_text(encoding="utf-8") if f.is_file() else None


def _builtin_names(package: str) -> list[str]:
    if _frozen is not None:
        return list(_frozen[package])
    return [name for name, _ in _builtin_files(package)]


def builtin_names() -> set[str]:
    """The names of brindle's own (built-in) profiles."""
    return set(_builtin_names("brindle.builtin_agents"))


class ProfileError(ValueError):
    """A profile file that can't be used as written: an ``extends`` cycle, or
    a native profile naming a Claude subscription token."""


SUBSCRIPTION_TOKEN = "CLAUDE_CODE_OAUTH_TOKEN"


def subscription_token_problem(profile: "Profile") -> str | None:
    """Why a native profile may not use ``CLAUDE_CODE_OAUTH_TOKEN`` (Anthropic's
    terms bar third parties from routing Claude subscription credentials), or
    None. Names the variable only, never a value."""
    if profile.api_key_env == SUBSCRIPTION_TOKEN or (
            profile.provider == "native" and SUBSCRIPTION_TOKEN in (profile.env or {})):
        return (f"profile {profile.name!r} uses {SUBSCRIPTION_TOKEN}, a Claude subscription token, "
                "which brindle's native provider may not send: use an API key "
                "(set api_key_env to its variable)")
    return None


MAX_EXTENDS_DEPTH = 10


@dataclass
class Profile:
    name: str
    description: str
    provider: str
    prompt: str
    model: str | None = None
    permission_mode: str | None = None
    allowed_tools: list[str] | None = None
    # Claude Code only; all off by default (see docs/guide.md, "Cheap workers").
    strict_mcp: bool = False                 # --strict-mcp-config: only brindle's MCP server
    setting_sources: list[str] | None = None  # --setting-sources, e.g. project,local
    effort: str | None = None                # --effort low|medium|high|xhigh|max
    headless: bool = False                   # run with `claude -p`, turn by turn
    tool_search: bool | None = None          # Claude Code's deferred tool loading (None: off for workers)
    # The native provider (brindle's own loop; see brindle.native): where the model is.
    # openai (chat completions) | anthropic (messages) | bedrock (Converse, with the
    # machine's AWS sign-in) | vertex (Anthropic on Vertex AI, with Google ADC)
    api: str | None = None
    base_url: str | None = None              # e.g. http://localhost:11434/v1; the cloud's own for bedrock/vertex
    region: str | None = None                # bedrock / vertex: e.g. us-east-1, us-east5, global
    project: str | None = None               # vertex: the Google Cloud project id
    api_key_env: str | None = None           # name of the variable holding the key, if one is needed
    context_tokens: int | None = None        # the model's window, less room for its reply
    # The model runs on this machine or the private network: air-gap mode (brindle.airgap)
    # lets this profile run even when its endpoint can't be checked (e.g. a hostname).
    local: bool = False
    # ``fallback: <profile>, ...``: for a native profile, what runs instead when
    # its model isn't served right now (see local_fallback).
    fallback: list[str] = field(default_factory=list)
    # Extra environment for the agent's process, from ``env.NAME: value`` lines.
    env: dict[str, str] = field(default_factory=dict)
    # --add-dir. Full tool access, not read access: edits and Bash reach these too,
    # and Claude Code loads any CLAUDE.md it finds in them. Added to the repo's own
    # add_dirs rather than replacing it; see load_profile.
    add_dirs: list[str] | None = None
    # The repo's ``worker_extra_read_dirs``, resolved: read-only access (Claude
    # Code ``Read(//dir/**)`` allow rules), set by load_profile, not the profile file.
    read_dirs: list[str] | None = None
    # Additional profile-local deny rules (JSON array of "KIND MATCH_TYPE MATCH").
    permission_denies: list[str] = field(default_factory=list)
    permission_denies_errors: list[str] = field(default_factory=list)
    # ``extends: <profile>``: the parent this profile was built on, if any
    # (already merged in; kept so `brindle profile show` can say so).
    extends: str | None = None
    # ``rules: [pack, ...]``: rule packs, the parent's first (see load_rule_packs).
    rules: list[str] = field(default_factory=list)
    # Guardrails (brindle Pro, feature ``guardrails``; see brindle.guardrails).
    # Globs relative to the worktree: the only files the worker may change /
    # read, and the only environment variables (besides brindle's own and the
    # provider's sign-in) its process starts with. None: no limit. Without
    # the feature they are ignored, with a warning (guardrails.effective).
    write_scope: list[str] | None = None
    read_scope: list[str] | None = None
    env_allow: list[str] | None = None
    # How the agent signs in: ``auto`` (a key from the environment or `brindle keys`
    # wins, else the CLI's own login), ``subscription`` (no key reaches the pane,
    # so the login is used) or ``api_key`` (refuse to start without a key).
    auth: str = "auto"
    # Set at launch (agents._profile_for), never by a profile file: brindle
    # tools taken out of the agent's context (Claude Code --disallowedTools,
    # Codex disabled_tools, OpenCode permission deny), and Claude Code's
    # 5-minute prompt cache instead of the hour-long one (FORCE_PROMPT_CACHING_5M).
    hidden_brindle_tools: list[str] | None = None
    short_cache: bool = False


AUTH_CHOICES = ("auto", "subscription", "api_key", "cloud")


@dataclass
class RulePack:
    """A rule pack: prompt text for the agent, plus mechanical rules brindle
    checks against the branch diff (see ``brindle.rule_checks``).

        ---
        name: security/backend
        description: No shell-outs, no evals, no secrets in code
        deny_deps: [pickle]              # imports/dependencies that may not be added
        require_tests_for: [tests/conftest.py] # opt-in: require a test file in the diff
        deny_patterns:                   # regexes no added line may match
          - shell=True
          - eval\\(
        direct_spawn_allowed:            # only these files may start a process directly
          - src/app/spawn.py
        ---
        Never shell out with shell=True...
    """
    name: str
    description: str
    prompt: str
    deny_deps: list[str] = field(default_factory=list)
    require_tests_for: list[str] = field(default_factory=list)
    deny_patterns: list[str] = field(default_factory=list)
    # Set: an added line of Python outside these globs (and outside tests) may
    # not start a process itself (subprocess, os.system, ...); see rule_checks.
    direct_spawn_allowed: list[str] = field(default_factory=list)
    source: str = ""   # where it was read from, for `brindle profile show`

    @property
    def mechanical(self) -> bool:
        return bool(self.deny_deps or self.require_tests_for or self.deny_patterns
                    or self.direct_spawn_allowed)


_QUOTED = re.compile(r"""(?:'(?:\\.|[^'\\])*'|"(?:\\.|[^"\\])*")""")


class _QuotedScalar(str):
    """A decoded scalar: commas/brackets in it are data even for ``_list``."""


def _unquoted(raw: str):
    """Yield syntax outside quotes, stopping at a whitespace-prefixed comment.

    Quotes open at a token boundary, so apostrophes in bare words stay literal.
    Within either quote style, a backslash protects the next character.
    """
    quote = ""
    escaped = False
    for i, char in enumerate(raw):
        if quote:
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == quote:
                quote = ""
        elif char in "'\"" and (i == 0 or raw[i - 1].isspace() or raw[i - 1] in "[,:{"):
            quote = char
        else:
            yield i, char
            if char == "#" and (i == 0 or raw[i - 1].isspace()):
                return


def _without_comment(raw: str) -> str:
    for i, char in _unquoted(raw):
        if char == "#" and (i == 0 or raw[i - 1].isspace()):
            return raw[:i]
    return raw


def _scalar(raw: str) -> str:
    if _QUOTED.fullmatch(raw):
        # Only the enclosing quote and backslash are escapes. Keep regex \s etc.
        return _QuotedScalar(re.sub(r"\\([\\" + raw[0] + r"])", r"\1", raw[1:-1]))
    return raw


def _value(raw: str) -> str:
    """Strip an unquoted comment and decode a scalar without losing its type."""
    return _scalar(_without_comment(raw.strip()).strip())


def _flag(value: str | None) -> bool:
    return (value or "").lower() in ("true", "yes", "on", "1")


def _list(value: str | None) -> list[str] | None:
    """Small list grammar: optional outer brackets, comma-separated items.

    An item is bare text or a single/double-quoted scalar. Inside quotes,
    backslash escapes that quote or another backslash; other escapes stay
    literal (for regexes). Commas, brackets and # inside quotes are data.
    Outside quotes, # starts a comment only at the start or after whitespace.
    A scalar is a one-item list. Block items arrive decoded and newline-joined.
    """
    if isinstance(value, _QuotedScalar):
        return [str(value)]
    value = value or ""
    if "\n" in value:
        items = [t.strip() for t in value.split("\n") if t.strip()]
        return items or None
    value = _without_comment(value).strip()
    if value.startswith("[") and value.endswith("]"):
        value = value[1:-1]
    ends = [i for i, char in _unquoted(value) if char == ","] + [len(value)]
    items = []
    start = 0
    for end in ends:
        item = value[start:end].strip()
        if item:
            items.append(str(_scalar(item)))
        start = end + 1
    return items or None


def _json_list(value: str | None) -> tuple[list[str], list[str]]:
    if not value:
        return [], []
    try:
        parsed = json.loads(value)
    except (ValueError, TypeError):
        return [], [value]
    if not isinstance(parsed, list):
        return [], [value]
    valid = [item for item in parsed if isinstance(item, str)]
    invalid = [repr(item) for item in parsed if not isinstance(item, str)]
    return valid, invalid


def _int(value: str | None) -> int | None:
    value = (value or "").strip().replace("_", "").replace(",", "")
    if value.lower().endswith("k") and value[:-1].isdigit():
        return int(value[:-1]) * 1000
    return int(value) if value.isdigit() else None


def _bool(value: str) -> bool:
    return value.strip().lower() in ('true', 'yes', 'on', '1')


_BLOCK_ITEM = re.compile(r"^\s+-\s*(.*)$")
_FRONTMATTER = re.compile(r"---[^\n]*\n(.*?)^---[ \t]*$(.*)", re.S | re.M)


def _frontmatter(text: str) -> tuple[dict[str, str], str]:
    """The ``key: value`` header and the body. A key with no value followed
    by indented ``- item`` lines is a block list, stored newline-joined (see
    ``_list``). Whole-line and trailing ``# comments`` are dropped."""
    meta, body = _parse_frontmatter(text)
    return meta.copy(), body


@lru_cache(maxsize=256)
def _parse_frontmatter(text: str) -> tuple[dict[str, str], str]:
    meta: dict[str, str] = {}
    body = text
    if not text.startswith("---"):
        return meta, body
    # the closing fence is a line of its own: a value may contain "---"
    m = _FRONTMATTER.match(text)
    if m is None:
        raise ProfileError("frontmatter opened with '---' is never closed with another '---' line")
    header, body = m.groups()
    last_key: str | None = None
    for line in header.strip("\n").splitlines():
        if line.lstrip().startswith("#") or not line.strip():
            continue
        item = _BLOCK_ITEM.match(line)
        if item and last_key is not None and (meta[last_key] == "" or "\n" in meta[last_key]):
            value = _value(item.group(1))
            if value:
                meta[last_key] = f"{meta[last_key]}\n{value}" if meta[last_key] else f"\n{value}"
            continue
        key, _, value = line.partition(":")
        if key.strip() and not key.startswith((" ", "\t")):
            last_key = key.strip()
            meta[last_key] = _value(value)
    return meta, body


def _parse(text: str, fallback_name: str) -> Profile:
    meta, body = _frontmatter(text)
    return _build(meta, body, fallback_name)


def _build(meta: dict[str, str], body: str, fallback_name: str) -> Profile:
    permission_denies, permission_denies_errors = _json_list(meta.get("permission_denies"))
    profile = Profile(
        name=meta.get("name", fallback_name),
        extends=meta.get("extends") or None,
        rules=_list(meta.get("rules")) or [],
        description=meta.get("description", ""),
        provider=meta.get("provider", "claude"),
        prompt=body.strip(),
        model=meta.get("model") or None,
        permission_mode=meta.get("permission_mode") or None,
        allowed_tools=_list(meta.get("allowed_tools")),
        strict_mcp=_flag(meta.get("strict_mcp")),
        setting_sources=_list(meta.get("setting_sources")),
        add_dirs=_list(meta.get("add_dirs")),
        permission_denies=permission_denies,
        permission_denies_errors=permission_denies_errors,
        effort=meta.get("effort") or None,
        tool_search=_bool(meta.get('tool_search')) if meta.get('tool_search') else None,
        headless=_flag(meta.get("headless")),
        api=meta.get("api") or None,
        base_url=meta.get("base_url") or None,
        region=meta.get("region") or None,
        project=meta.get("project") or None,
        api_key_env=meta.get("api_key_env") or None,
        context_tokens=_int(meta.get("context_tokens")),
        local=_flag(meta.get("local")),
        fallback=_list(meta.get("fallback")) or [],
        env={k[4:]: v for k, v in meta.items() if k.startswith("env.") and k[4:]},
        write_scope=_list(meta.get("write_scope")),
        read_scope=_list(meta.get("read_scope")),
        env_allow=_list(meta.get("env_allow")),
        auth=(meta.get("auth") or "auto").strip().lower(),
    )
    if profile.auth not in AUTH_CHOICES:
        raise ProfileError(f"profile {profile.name!r} has auth: {profile.auth!r}; "
                           f"choose from {', '.join(AUTH_CHOICES)}")
    problem = subscription_token_problem(profile)
    if problem:
        raise ProfileError(problem)
    return profile


def _search_dirs(repo_root: str | None) -> list[Path]:
    dirs = []
    if repo_root:
        dirs.append(Path(repo_root) / CONFIG_DIR / "agents")
    dirs.append(user_profiles_dir())
    return dirs


def _with_repo_add_dirs(profile: Profile, repo_root: str | None) -> Profile:
    """Union the repo's ``add_dirs`` with the profile's, resolved and checked.

    The repo config is the primary home: a shared build cache or a folder of
    profiles beside the repo is a property of the repository, so every profile
    launched in it needs the same list and copies would drift. A profile adds to
    that list for a role that needs more, and never removes from it, which keeps
    the result easy to reason about.

    Entries are resolved against the repo root rather than passed through, because
    a worktree is the process's working directory and a relative path would
    otherwise mean ``<repo>/.brindle/worktrees/<branch>/<path>``. A leading ``~``
    is expanded first, since nothing downstream runs a shell that would.
    Checking that they exist is left to launch (see ``missing_add_dirs``): this
    runs every time a profile is loaded, several times per launch and on every
    resume, and one launch should say so once.
    """
    if repo_root is None:
        return profile

    from brindle.config import load_repo_config

    root = Path(repo_root)
    merged: list[str] = []
    for entry in [*load_repo_config(repo_root).add_dirs, *(profile.add_dirs or [])]:
        entry = str(entry).strip()
        if not entry:
            continue
        try:
            path = Path(entry).expanduser()
        except RuntimeError:
            # An unknown user (a typo like ~typo/cache) or no home directory.
            # Kept as written so missing_add_dirs reports it at launch; raising
            # here would fail every load_profile, and with it every launch.
            if entry not in merged:
                merged.append(entry)
            continue
        resolved = str(path if path.is_absolute() else (root / path).resolve())
        if resolved not in merged:
            merged.append(resolved)
    read_dirs: list[str] = []
    for entry in load_repo_config(repo_root).worker_extra_read_dirs:
        entry = str(entry).strip()
        if entry:
            path = Path(entry).expanduser()
            resolved = str(path if path.is_absolute() else (root / path).resolve())
            if resolved not in read_dirs:
                read_dirs.append(resolved)
    return replace(profile, add_dirs=merged or None, read_dirs=read_dirs or None)


def missing_add_dirs(profile: Profile) -> list[str]:
    """The profile's ``add_dirs`` that do not exist. Claude Code ignores an
    ``--add-dir`` that does not exist, so without this the failure would be the
    one the field exists to prevent, silently."""
    return [d for d in profile.add_dirs or [] if not Path(d).is_dir()]


def lint_profile(name: str, repo: str | None) -> tuple[list[str], list[str]]:
    """(errors, warnings) for one profile."""
    from brindle import providers
    from brindle.rule_checks import compile_patterns

    errors: list[str] = []
    warnings: list[str] = []
    try:
        p = load_profile(name, repo)
    except (KeyError, ProfileError) as e:
        return [str(e)], []
    try:
        providers.get_provider(p.provider)
    except KeyError as e:
        errors.append(str(e))
    for pack_name in p.rules:
        try:
            pack = load_rule_pack(pack_name, repo)
        except (KeyError, ProfileError) as e:
            errors.append(str(e))
            continue
        _, bad = compile_patterns(pack)
        errors.extend(f"rule pack {pack_name}: deny_patterns entry doesn't compile: {b}" for b in bad)
        if not pack.prompt and not pack.mechanical:
            warnings.append(f"rule pack {pack_name} is empty")
    errors.extend(f"permission_denies: invalid entry {e}" for e in p.permission_denies_errors)
    if not p.prompt.strip():
        warnings.append("the prompt is empty")
    for d in missing_add_dirs(p):
        warnings.append(f"add_dirs entry doesn't exist: {d}")
    return errors, warnings


_ORG_FEATURE = "org_profiles"   # brindle.pro.org_profiles.FEATURE, checked before importing it


def _org_entitled() -> bool:
    """Whether the (cached) entitlement includes the org library: without
    it, profile lookups never load or enter brindle.pro.org_profiles."""
    try:
        from brindle.pro import license

        return license.has(_ORG_FEATURE)
    except Exception:  # noqa: BLE001
        return False


def _org_item(kind: str, name: str):
    """The org library's profile or rule pack ``name`` (brindle Team, feature
    ``org_profiles``; see ``brindle.pro.org_profiles``), or None: no
    entitlement, no usable library, or no such item."""
    if not _org_entitled():
        return None
    try:
        from brindle.pro import org_profiles

        return org_profiles.items(kind).get(name)
    except Exception:  # noqa: BLE001 - the org tier is optional; never break local lookups
        return None


def _org_names(kind: str) -> set[str]:
    if not _org_entitled():
        return set()
    try:
        from brindle.pro import org_profiles

        return set(org_profiles.items(kind))
    except Exception:  # noqa: BLE001
        return set()


_shadow_warned: set[tuple[str, str]] = set()


def _pinned_over(kind: str, name: str, found: list[Path]) -> None:
    """Warn (once) that the repo or user file(s) ``found`` for a pinned org
    item are ignored."""
    for f in found:
        if (str(f), name) not in _shadow_warned:
            _shadow_warned.add((str(f), name))
            log.warning("brindle: %s is ignored: the %s %r is pinned by your org, so a repo or "
                        "user file can't replace it", f, kind, name)


def _read(name: str, repo_root: str | None) -> tuple[str, str] | None:
    """The text of ``<name>.md`` and where it came from. An old built-in id
    (see ``model_names.ALIASES``) that no file has under its own name reads
    the renamed profile."""
    found = _read_exact(name, repo_root)
    if found is None and name in model_names.ALIASES:
        found = _read_exact(model_names.ALIASES[name], repo_root)
    return found


@_request_cached
def _read_exact(name: str, repo_root: str | None) -> tuple[str, str] | None:
    """The text of ``<name>.md`` and where it came from, by lookup order:
    the repo, the user, the org's library, the built-ins. A pinned org
    profile comes before the repo and user files."""
    reads = _request_reads.get()
    if reads and (draft := reads.get("draft")) and draft[0] == name:
        return draft[1], str(user_profiles_dir() / f"{name}.md")
    org = _org_item("profile", name)
    local = [d / f"{name}.md" for d in _search_dirs(repo_root)]
    for f in local:
        _watch_file(f)
    if org is not None and org.pinned:
        _pinned_over("agent profile", name, [f for f in local if f.is_file()])
        return org.text, f"org profile {name}"
    for f in local:
        if reads is not None:
            revision = _file_revision(f)
            if revision is None:
                continue
            if isinstance(revision, FileRevision):
                if stat.S_ISREG(revision.mode):
                    try:
                        return _profile_text(f, revision), str(f)
                    except OSError:
                        pass
                else:
                    continue
        if f.is_file():
            return f.read_text(encoding="utf-8"), str(f)
    if org is not None:
        return org.text, f"org profile {name}"
    builtin = _builtin_text("brindle.builtin_agents", name)
    if builtin is not None:
        return builtin, f"built-in profile {name}"
    return None


def current_name(name: str, repo_root: str | None = None) -> str:
    """The id ``name`` runs as. An old built-in id becomes its renamed profile,
    unless the repo, the person or the org has a profile file under the old
    name: that custom profile keeps its own name."""
    if name in model_names.ALIASES and _read_exact(name, repo_root) is None:
        return model_names.ALIASES[name]
    return name


# The base profiles a role is named after; brindle's own helpers share one role.
_BASE_ROLES = {"developer": "developer", "reviewer": "reviewer", "supervisor": "supervisor",
               "coordinator": "helper", "subagent": "helper"}
# Before profiles stated a role, developer-* and reviewer-* were those roles by name.
_LEGACY_ROLE = re.compile(r"^(developer|reviewer)(?:-|$)")


@_request_cached
def base_role(name: str, repo_root: str | None = None) -> str | None:
    """The role ``name`` works in: developer, reviewer, supervisor, helper
    (brindle's coordinator and subagent) or a custom role. It is the
    ``role:`` nearest ``name`` along its ``extends`` chain (a built-in base
    profile states its own, and a profile built on it inherits it); with
    none, the base of the chain names it. None when there is no such profile,
    or a profile along the chain can't be read."""
    current, seen = name, set()
    while True:
        found = _read(current, repo_root)
        if found is None:
            if current == name:
                return None
            break    # a missing parent is still the base it names
        try:
            meta = _frontmatter(found[0])[0]
        except ProfileError:
            return None     # unreadable along the chain: the role is unknown (lint reports why)
        if meta.get("role"):
            return meta["role"]
        parent = meta.get("extends", "")
        if not parent or parent in seen or len(seen) > MAX_EXTENDS_DEPTH:
            break
        seen.add(current)
        current = parent
    if current in _BASE_ROLES:
        return _BASE_ROLES[current]
    # A standalone profile under the old naming (a person's copy of developer-heavy, say).
    legacy = _LEGACY_ROLE.match(current)
    return legacy.group(1) if legacy else current


def profile_source(name: str, repo_root: str | None = None) -> str | None:
    """Where ``name`` is read from: a path, or "built-in profile <name>"."""
    found = _read(name, repo_root)
    return found[1] if found else None


def existing_profiles(names: Iterable[str | None], repo_root: str | None) -> list[str]:
    """Keep the configured order of profiles that still exist."""
    return [name for name in names if name and profile_source(name, repo_root) is not None]


def _merge_rules(parent: str | None, child: str | None) -> str:
    """The parent's packs, then the child's new ones, in block-list form."""
    merged: list[str] = []
    for pack in [*(_list(parent) or []), *(_list(child) or [])]:
        if pack not in merged:
            merged.append(pack)
    return "\n" + "\n".join(merged) if merged else ""


def _merge(parent_meta: dict[str, str], parent_body: str,
           meta: dict[str, str], body: str) -> tuple[dict[str, str], str]:
    merged = {**parent_meta, **meta}
    rules = _merge_rules(parent_meta.get("rules"), meta.get("rules"))
    if rules:
        merged["rules"] = rules
    else:
        merged.pop("rules", None)
    return merged, "\n\n".join(p for p in (parent_body.strip(), body.strip()) if p)


def _resolve(name: str, repo_root: str | None, chain: tuple[str, ...] = (), *,
             text: str | None = None) -> tuple[dict[str, str], str]:
    """``name``'s frontmatter and body with its ``extends`` chain folded in:
    the child's fields override the parent's, ``rules`` packs accumulate, and
    the child's prompt follows the parent's. ``chain`` is the profiles that
    led here, for cycle detection. ``text`` supplies the leaf before it is saved."""
    if text is None:
        found = _read(name, repo_root)
        if found is None:
            if chain:
                raise KeyError(f"profile {chain[-1]!r} extends {name!r}, and there is no profile named {name!r}")
            raise KeyError(f"no agent profile named {name!r}")
        text = found[0]
    meta, body = _frontmatter(text)
    parent = meta.pop("extends", "")
    if not parent:
        return meta, body
    if parent in (*chain, name):
        cycle = " -> ".join((*chain, name, parent))
        raise ProfileError(f"profile {name!r} extends itself: {cycle}")
    if len(chain) >= MAX_EXTENDS_DEPTH:
        raise ProfileError(
            f"profile {chain[0]!r} extends more than {MAX_EXTENDS_DEPTH} profiles deep: "
            + " -> ".join((*chain, name, parent))
        )
    parent_meta, parent_body = _resolve(parent, repo_root, (*chain, name))
    return _merge(parent_meta, parent_body, {**meta, "extends": parent}, body)


_ROLE_ROOTS = {"developer", "reviewer", "supervisor"}
_MODEL_FIELDS = {"provider", "model", "effort", "api", "base_url", "region", "project", "api_key_env",
                 "context_tokens", "local", "fallback", "auth", "headless", "strict_mcp",
                 "setting_sources", "tool_search"}
_PROVIDER_BASES = {"codex": "gpt", "antigravity": "gemini", "opencode": "opencode",
                   "native": "qwen3-coder"}


def beyond_the_model(profile: Profile) -> dict:
    """What ``profile`` says about how its agent behaves: everything but the
    model it runs on and its labels."""
    ignored = _MODEL_FIELDS | {"name", "description", "extends", "env"}
    return {key: value for key, value in vars(profile).items() if key not in ignored}


def _agent_layer(name: str, repo_root: str | None, *, stop_at: str | None = None
                 ) -> tuple[str, dict[str, str], str]:
    """The role root and layers above it (or a provider base), merged as usual."""
    _resolve(name, repo_root)  # validate missing parents, cycles and depth first
    layers = []
    current = current_name(name, repo_root)
    root = "developer"
    while current not in _ROLE_ROOTS and current != stop_at:
        meta, body = _frontmatter(_read(current, repo_root)[0])
        layers.append((meta, body))
        parent = meta.get("extends")
        if not parent:
            if meta.get("role") in _ROLE_ROOTS:
                root = meta["role"]
            break
        current = current_name(parent, repo_root)
    else:
        root = current
    merged, prompt = {}, ""
    for meta, body in reversed(layers):
        merged, prompt = _merge(merged, prompt, meta, body)
    return root, merged, prompt


def kind_of(name: str, repo_root: str | None = None) -> str:
    """Classify an existing profile without changing how legacy profiles load."""
    current = current_name(name, repo_root)
    canonical = model_names.canonical(current)
    if current == canonical and canonical.startswith(("dev.", "review.")) and canonical in builtin_names():
        return "model"
    _, meta, _ = _agent_layer(current, repo_root)
    return "pinned" if any(key in meta for key in ("provider", "model", "effort")) else "agent"


def agent_root(name: str, repo_root: str | None = None) -> str:
    """The role root (developer, reviewer or supervisor) ``compose`` builds
    agent ``name`` on."""
    return _agent_layer(name, repo_root)[0]


def compose(agent: str, model: str, repo_root: str | None = None) -> Profile:
    """Join an agent's role layer to a model, retaining the provider's tool ceiling.

    Keep same-role model layers above the provider base. Across roles, take only
    runtime fields so a reviewer never inherits developer tools or instructions.
    """
    return launch_profile(compose_sources(agent, model, repo_root), repo_root)


def compose_base(root: str, provider: str) -> str:
    """The profile a composed agent's role ``root`` starts from on ``provider``."""
    if root not in ("developer", "reviewer") or provider == "claude":
        return root
    suffix = _PROVIDER_BASES.get(provider)
    if suffix is None:
        raise ProfileError(f"no {root} base for provider {provider!r}")
    return f"{'dev' if root == 'developer' else 'review'}.{suffix}"


def ships_with_brindle(name: str, repo_root: str | None) -> bool:
    """Whether ``name``, and everything it extends, is read from brindle's own files."""
    current, seen = current_name(name, repo_root), set()
    while current and current not in seen:
        seen.add(current)
        found = _read(current, repo_root)
        if found is None or not found[1].startswith("built-in "):
            return False
        current = _frontmatter(found[0])[0].get("extends")
    return True


def compose_sources(agent: str, model: str, repo_root: str | None = None) -> tuple[Profile, bool]:
    """Compose the role and model sources and report whether they set auth."""
    if kind_of(agent, repo_root) != "agent":
        raise ProfileError(f"profile {agent!r} pins a model; use it directly")
    root, layer, prompt = _agent_layer(agent, repo_root)
    model = current_name(model, repo_root)
    model_meta, _ = _resolve(model, repo_root)
    base = compose_base(root, model_meta.get("provider", "claude"))
    base_meta, base_body = _resolve(base, repo_root)
    if base_role(model, repo_root) == root:
        _, model_layer, model_prompt = _agent_layer(model, repo_root, stop_at=base)
        meta, body = _merge(base_meta, base_body, model_layer, model_prompt)
    else:
        meta, body = base_meta, base_body
    # Only the selected model supplies runtime fields, including their absence:
    # a hosted native model must not inherit the local role base's Ollama endpoint.
    runtime = {key: value for key, value in model_meta.items()
               if key in _MODEL_FIELDS or key.startswith("env.")}
    meta = {key: value for key, value in meta.items()
            if key not in _MODEL_FIELDS and not key.startswith("env.")}
    meta.update(runtime)
    layer = {key: value for key, value in layer.items()
             if key not in _MODEL_FIELDS and key not in ("name", "extends", "role")}
    meta, body = _merge(meta, body, layer, prompt)
    tools = _list(base_meta.get("allowed_tools"))
    requested = _list(meta.get("allowed_tools")) or []
    if tools is not None:
        tools = [tool for tool in tools if tool in requested]
    else:
        tools = _list(meta.get("allowed_tools"))
    profile = replace(_build(meta, body, model), name=model, allowed_tools=tools)
    return profile, "auth" in meta


@_request_cached
def _load(name: str, repo_root: str | None) -> Profile:
    return _apply_connection(load_sources(name, repo_root), repo_root)


def load_sources(name: str, repo_root: str | None, *, text: str | None = None) -> tuple[Profile, bool]:
    """Resolve a legacy profile's sources and report whether they set auth."""
    if text is None and name in model_names.ALIASES and _read_exact(name, repo_root) is None:
        name = model_names.ALIASES[name]     # an old built-in id: load the renamed profile
    meta, body = _resolve(name, repo_root, text=text)
    return replace(_build(meta, body, name), name=name), "auth" in meta


def _apply_connection(source: tuple[Profile, bool], repo_root: str | None) -> Profile:
    profile, explicit_auth = source
    if explicit_auth:
        return profile
    # No auth: of its own: how the person chose to connect its provider.
    from brindle import connections

    return connections.apply(profile, repo_root)


def launch_profile(source: tuple[Profile, bool], repo_root: str | None) -> Profile:
    """Apply the current connection, directory settings and native model catalog."""
    return _with_catalog_model(_with_repo_add_dirs(_apply_connection(source, repo_root), repo_root))


@_request_cached
def load_profile(name: str, repo_root: str | None = None) -> Profile:
    """The profile in ``<name>.md``, with its ``extends`` parent folded in.
    An old built-in id loads its renamed profile, and that is the ``name``
    then. Otherwise ``name`` is always ``name``, even if the file's
    frontmatter says otherwise (a copied profile whose name wasn't changed): agents record it,
    and a resume or relaunch loads the profile again by that name, so it must
    find this same file, permissions and all. Raises KeyError when there is
    no such profile (or no such parent) and ProfileError on an extends cycle."""
    return _with_catalog_model(_with_repo_add_dirs(_load(name, repo_root), repo_root))


def _with_catalog_model(profile: Profile) -> Profile:
    """A native profile with ``model: <provider>/<model>`` names a Models.dev
    model: fill in its endpoint from the catalog (see brindle.native.catalog).
    Fields the profile sets itself win. A profile with a ``base_url`` is only
    resolved when that is the catalog provider's own API URL; otherwise the
    slash is part of the model id (OpenRouter's ``deepseek/deepseek-chat``) and
    the profile is left as written. A recognized Azure URL can resolve on a
    cold cache when the profile needs the catalog to fill in its API or key."""
    if profile.provider != "native" or "/" not in (profile.model or ""):
        return profile
    if (profile.api or "").lower() in ("bedrock", "vertex"):
        return profile     # a Bedrock ARN or Vertex id: the slash is the model id's own
    from brindle.native import catalog

    catalog.refresh_async()      # background, for a stale cache only
    table = None
    needs_azure_catalog = False
    if profile.base_url:
        needs_azure_catalog = (
            not (profile.api and profile.api_key_env)
            and catalog.is_azure_url(profile.model, profile.base_url)
        )
        table = catalog._read_cache()
        if not needs_azure_catalog and (table is None or not catalog.is_own_url(
                profile.model, profile.base_url, table)):
            return profile
    try:
        found = catalog.resolve(profile.model, table, base_url=profile.base_url)
    except catalog.CatalogError as e:
        if profile.base_url and not needs_azure_catalog:
            return profile
        raise ProfileError(f"profile {profile.name!r}: {e}") from e
    resolved = replace(
        profile, model=found.model, base_url=found.base_url,
        api=profile.api or found.api,
        api_key_env=profile.api_key_env or found.api_key_env,
        context_tokens=profile.context_tokens or found.context_tokens)
    problem = subscription_token_problem(resolved)
    if problem:
        raise ProfileError(problem)
    return resolved


def local_fallback(profile: Profile, repo_root: str | None = None) -> str | None:
    """When ``profile`` is a native profile on this machine whose model isn't
    served right now (Ollama isn't running, or the model isn't pulled), the
    first of its ``fallback`` profiles that loads; the worker then runs, and
    is recorded, as that profile. None otherwise: a hosted endpoint (say a
    profile that extends developer-local onto OpenRouter) is never swapped."""
    from brindle import airgap

    if profile.provider != "native" or not profile.fallback:
        return None
    if not (profile.local or airgap.is_local_url(profile.base_url)):
        return None
    from brindle.native import runner

    if runner.served(profile):
        return None
    from brindle.service.routing import RoutingPolicy

    gate = RoutingPolicy.load(repo_root or "")
    for other in profile.fallback:
        try:
            candidate = load_profile(other, repo_root)
        except (KeyError, ProfileError):
            continue
        if gate.refusal(candidate, loaded_profile=True):
            continue
        return other
    return None


# -- rule packs ---------------------------------------------------------------


_PACK_NAME = re.compile(r"^[A-Za-z0-9_.-]+(?:/[A-Za-z0-9_.-]+)*$")


def _rule_dirs(repo_root: str | None) -> list[Path]:
    dirs = []
    if repo_root:
        dirs.append(Path(repo_root) / CONFIG_DIR / "rules")
    dirs.append(brindle_home() / "rules")
    return dirs


def _read_pack(name: str, repo_root: str | None) -> tuple[str, str] | None:
    parts = name.split("/")
    org = _org_item("pack", name)
    local = [d.joinpath(*parts[:-1], f"{parts[-1]}.md") for d in _rule_dirs(repo_root)]
    for f in local:
        _watch_file(f)
    if org is not None and org.pinned:
        _pinned_over("rule pack", name, [f for f in local if f.is_file()])
        return org.text, f"org rule pack {name}"
    for f in local:
        if f.is_file():
            return f.read_text(encoding="utf-8"), str(f)
    if org is not None:
        return org.text, f"org rule pack {name}"
    builtin = _builtin_text("brindle.builtin_rules", name)
    if builtin is not None:
        return builtin, f"built-in rule pack {name}"
    return None


def load_rule_pack(name: str, repo_root: str | None = None) -> RulePack:
    """The rule pack ``name`` (``security/backend`` is ``security/backend.md``)
    from ``.brindle/rules/``, ``~/.brindle/rules/`` or brindle's built-ins.
    Raises KeyError when there is none, ProfileError on a name that isn't a
    plain relative path."""
    if not _PACK_NAME.match(name) or ".." in name.split("/"):
        raise ProfileError(f"rule pack name {name!r} must be like security/backend")
    found = _read_pack(name, repo_root)
    if found is None:
        raise KeyError(f"no rule pack named {name!r}")
    text, source = found
    meta, body = _frontmatter(text)
    return RulePack(
        name=name,
        description=meta.get("description", ""),
        prompt=body.strip(),
        deny_deps=_list(meta.get("deny_deps")) or [],
        require_tests_for=_list(meta.get("require_tests_for")) or [],
        deny_patterns=_list(meta.get("deny_patterns")) or [],
        direct_spawn_allowed=_list(meta.get("direct_spawn_allowed")) or [],
        source=source,
    )


LEARNED_PACK = "learned"   # .brindle/rules/learned.md, written by `brindle rules accept`


def learned_pack_path(repo_root: str | Path) -> Path:
    return Path(repo_root) / CONFIG_DIR / "rules" / f"{LEARNED_PACK}.md"


def load_rule_packs(profile: Profile, repo_root: str | None = None, *,
                    required: tuple[str, ...] | None = None) -> list[RulePack]:
    """The packs ``profile.rules`` names, in order, then the repo's learned
    rules (``.brindle/rules/learned.md``, see ``brindle.learned_rules``) when
    it has any: those apply to every profile in the repo. A missing pack
    raises KeyError: a rule that silently doesn't apply is worse than a
    launch that says which file to write."""
    if required is None:
        required = required_rule_packs(repo_root)
    # A required name always comes from the org library, even when the profile
    # lists it too: a repo or user file of that name must not stand in for it.
    packs = [load_rule_pack(name, repo_root) for name in profile.rules if name not in required]
    if repo_root:
        _watch_file(learned_pack_path(repo_root))
    if repo_root and LEARNED_PACK not in profile.rules and learned_pack_path(repo_root).is_file():
        packs.append(load_rule_pack(LEARNED_PACK, repo_root))
    packs.extend(_required_packs(required))
    team = _team_rules_pack(repo_root)
    if team is not None:
        packs.append(team)
    return packs


TEAM_RULES_PACK = "team-rules"


def _team_rules_pack(repo_root: str | None) -> RulePack | None:
    """The org's team rules that apply in this repository (Team chat, card r2), as one pack of
    guidance: prompt text only, never a mechanical check, so a team rule cannot fail a branch. Only for
    a repository a live channel of the library's org links: an unlinked one keeps its own rules alone."""
    if not _org_entitled() or not repo_root:
        return None
    try:
        from brindle import chat_cache
        from brindle.pro import org_profiles

        lib = org_profiles.library()
        if lib is None:
            return None
        address = chat_cache.repo_address(repo_root)
        rules = org_profiles.team_rules_for(address, lib)
        if not rules or not chat_cache.repo_linked_here(lib.org_id, address):
            return None
    except Exception:  # noqa: BLE001 - the org tier is optional; never break local lookups
        return None
    lines = "\n".join(f"- {' '.join(r.text.split())}" for r in rules)
    return RulePack(name=TEAM_RULES_PACK, description="Your team's rules (guidance from the org library)",
                    prompt=f"Your team agreed these rules; follow them as guidance:\n{lines}",
                    source="org team rules")


def required_rule_packs(repo_root: str | None) -> tuple[str, ...]:
    try:
        from brindle.pro import rollout
    except ImportError:  # the enterprise tier is optional
        return ()
    return tuple(rollout.required_packs(repo_root))


def _required_packs(names: Iterable[str]) -> list[RulePack]:
    """The org's required rule packs (Enterprise ``managed_rollout``), read
    from the org library only, for every profile. A required pack the library
    doesn't have raises KeyError, like any missing pack."""
    out = []
    for name in names:
        org = _org_item("pack", name)
        if org is None:
            raise KeyError(f"no rule pack named {name!r} in the org library (required by your org)")
        meta, body = _frontmatter(org.text)
        out.append(RulePack(
            name=name, description=meta.get("description", ""), prompt=body.strip(),
            deny_deps=_list(meta.get("deny_deps")) or [],
            require_tests_for=_list(meta.get("require_tests_for")) or [],
            deny_patterns=_list(meta.get("deny_patterns")) or [],
            direct_spawn_allowed=_list(meta.get("direct_spawn_allowed")) or [],
            source=f"org rule pack {name}"))
    return out


def list_rule_packs(repo_root: str | None = None) -> list[str]:
    """Every rule pack name that would load, the nearest definition winning."""
    names = set(_builtin_names("brindle.builtin_rules"))
    names.update(_org_names("pack"))
    for d in _rule_dirs(repo_root):
        if d.is_dir():
            for f in d.rglob("*.md"):
                names.add(f.relative_to(d).with_suffix("").as_posix())
    return sorted(names)


PROFILE_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")

PROFILE_TEMPLATE = """---
name: {name}
description: {description}
{head}{rules}---
{prompt}
"""


def profile_text(name: str, description: str, prompt: str, *, extends: str | None = None,
                 provider: str = "claude", model: str | None = None, effort: str | None = None,
                 rules: list[str] | None = None) -> str:
    """The file text of a new profile, as `brindle profile new` and
    ``POST /v1/profiles`` write it: built on ``extends`` when given, else on
    ``provider`` (with its ``model`` and ``effort`` when set)."""
    head = f"extends: {extends}\n" if extends else f"provider: {provider}\n"
    head += f"model: {model}\n" if model else ""
    head += f"effort: {effort}\n" if effort else ""
    return PROFILE_TEMPLATE.format(
        name=name, description=" ".join(description.split()) or f"A {name} agent", head=head,
        rules=f"rules: {', '.join(rules)}\n" if rules else "", prompt=prompt)


def edit_profile_text(text: str, fields: dict[str, str | None], prompt: str | None) -> str:
    """Replace selected frontmatter fields, retaining the other lines as written.
    A field given as None is dropped."""
    _, body = _frontmatter(text)  # report an unclosed header before editing
    header = _FRONTMATTER.match(text) if text.startswith("---") else None
    lines = []
    replacing = False
    for line in header[1].splitlines(keepends=True) if header else []:
        if not line.strip() or line.lstrip().startswith("#"):
            lines.append(line)
            continue
        if not line.startswith((" ", "\t")):
            replacing = line.partition(":")[0].strip() in fields
        if not replacing:
            lines.append(line)
    lines.extend(f"{key}: {value}\n" for key, value in fields.items() if value is not None)
    tail = (body if header else f"\n{body}") if prompt is None else f"\n{prompt}\n"
    return "---\n" + "".join(lines) + "---" + tail


def _mechanical_lines(pack: RulePack) -> list[str]:
    lines = []
    if pack.deny_deps:
        lines.append("no new import of, or dependency on: " + ", ".join(pack.deny_deps))
    if pack.require_tests_for:
        lines.append("a change to " + ", ".join(f"`{g}`" for g in pack.require_tests_for)
                     + " must come with a test file in the same diff")
    if pack.deny_patterns:
        lines.append("no added line may match: " + ", ".join(f"/{p}/" for p in pack.deny_patterns))
    if pack.direct_spawn_allowed:
        lines.append("an added line may start a process directly (subprocess, os.system, asyncio "
                     "subprocesses) only in: " + ", ".join(f"`{g}`" for g in pack.direct_spawn_allowed))
    return lines


def rules_prompt(packs: list[RulePack]) -> str:
    """The packs' text for an agent's prompt: each pack's prose, then the
    mechanical rules spelled out, since those are what brindle checks."""
    if not packs:
        return ""
    parts = ["Rules (your profile's rule packs). brindle checks the branch against the "
             "mechanical ones before it is reviewed or merged, and a violation comes back "
             "to you like a failed check:"]
    for pack in packs:
        title = f"## Rules: {pack.name}" + (f": {pack.description}" if pack.description else "")
        body = [title]
        if pack.prompt:
            body.append(pack.prompt)
        mechanical = _mechanical_lines(pack)
        if mechanical:
            body.append("Checked mechanically:\n" + "\n".join(f"- {m}" for m in mechanical))
        parts.append("\n".join(body))
    return "\n\n".join(parts)


def profile_rules_for(name: str, repo_root: str | None = None):
    """Return profile denies, treating a deleted profile as no override."""
    from brindle import permissions

    try:
        return permissions.profile_rules(load_profile(name, repo_root))
    except KeyError:
        return []


def profile_names(repo_root: str | None = None) -> list[str]:
    """Profile names in the lookup directories and enabled built-ins."""
    from brindle.native import runtime

    names = set(_builtin_names("brindle.builtin_agents"))
    names.difference_update(runtime.PROFILES - runtime.active_profiles(repo_root))
    names.update(_org_names("profile"))
    for d in _search_dirs(repo_root):
        if d.is_dir():
            names.update(f.stem for f in d.glob("*.md"))
    return sorted(names)


def list_profiles(repo_root: str | None = None) -> list[Profile]:
    """Every profile, resolved (``extends`` folded in) when it can be: one
    that can't (a cycle, a missing parent) is listed as written, so one bad
    file doesn't hide the rest; ``brindle profile lint`` reports it."""
    seen: dict[str, Profile] = {}
    for name in profile_names(repo_root):
        try:
            p = _load(name, repo_root)
        except (KeyError, ProfileError):
            found = _read(name, repo_root)
            if found is None:
                continue
            try:
                p = replace(_parse(found[0], name), name=name)
            except ProfileError:
                continue   # unreadable even as written; `brindle profile lint` reports it
        seen[p.name] = p
    return sorted(seen.values(), key=lambda p: p.name)
