"""Learned rules (brindle Pro ``learned_rules``): rules suggested from review
findings that keep coming back.

Every review that asks for changes is a finding (its summary, from the
``review`` rows of ``brindle.history``, which mirror the ``reviews`` table
and outlive session pruning), filed under the repo and the profile of the
worker whose branch it was about. ``refresh`` hands the findings it hasn't
seen yet to one small model call (the grouping step: the repo's
``learned_rules_profile``, else a local model that answers, else the
cheapest Claude model), together with the groups already known, and the
model files each finding under a group: a recurring problem, with a rule
that would have prevented it. When a group's findings span
``learned_rules_repeats`` tasks (distinct branches; 3 by default), it is
suggested: in the supervisor's ``get_progress`` and in ``brindle rules
suggest``. A person decides:

- ``brindle rules accept <key>`` adds the rule to ``.brindle/rules/learned.md``
  in the checkout it runs in,
  a rule pack every profile in the repo gets (``profiles.load_rule_packs``):
  its text joins the agents' prompts, and when the finding maps to a
  ``deny_patterns``, ``deny_deps`` or ``require_tests_for`` rule, that is
  checked against each branch's diff too (``brindle.rule_checks``). The file
  is meant to be committed, so the rule is reviewed like any other change.
- ``brindle rules reject <key>`` remembers the rejection: findings the model
  files under that group later keep it rejected, and it is never proposed
  again.

Fails closed: without the entitlement (or with an unreadable license)
nothing is grouped or suggested. A rule already in learned.md keeps
applying, as any rule pack in the repo does.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import shutil
import stat
import subprocess
import threading
import time
import uuid
from collections.abc import Iterator
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass, field
from functools import partial
from pathlib import Path
from typing import Callable

from brindle.db import DB, HistoryEntry, LearnedRule
from brindle.redact import mask

log = logging.getLogger(__name__)

FEATURE = "learned_rules"
PRO_MESSAGE = ("Learned rules (suggested from repeated review findings) are part of brindle Pro: "
               "see `brindle account`.")
DEFAULT_REPEATS = 3
MAX_FINDINGS_PER_CALL = 60      # the oldest unseen ones first; the rest wait for the next call
FINDING_CHARS = 1200
CALL_TIMEOUT = 300
CHECK_KEYS = ("deny_patterns", "deny_deps", "require_tests_for")
# The pack's own lists that no learned rule adds to, kept as they are when it
# is rewritten (brindle's repo lists its direct-spawn allowlist there).
KEPT_KEYS = ("direct_spawn_allowed",)

# What submit_review records for a branch review (agents.submit_review); a
# completion audit's verdict reads differently and isn't a finding.
_REVIEW = re.compile(r"^Review of (?P<branch>\S+) \(workspace \S+\) at \w+: CHANGES REQUESTED\n\n(?P<summary>.*)\Z",
                     re.S)


class LearnedRulesError(RuntimeError):
    pass


def entitled() -> bool:
    """Whether the plan includes learned rules. Fails closed: no license, an
    unreadable one, or any error means no."""
    from brindle.pro import license

    try:
        return license.has(FEATURE)
    except Exception:  # noqa: BLE001 -- an unreadable license is "not entitled"
        return False


def require_entitled() -> None:
    if not entitled():
        raise LearnedRulesError(PRO_MESSAGE)


# -- findings -------------------------------------------------------------------------


@dataclass(frozen=True)
class Finding:
    id: int          # its history row
    branch: str      # the task it came from
    profile: str     # the profile of the worker whose branch was reviewed
    text: str        # the reviewer's summary


def _worker_profile(db: DB, repo_root: str, branch: str, before_id: int) -> str | None:
    profile = db.branch_worker_profile(repo_root, branch, before_id)
    if profile:
        return profile
    from brindle import agents

    for ws in db.find_workspaces(repo_root):
        if ws.branch == branch:
            worker = agents.workspace_worker(db, ws)
            if worker:
                return worker.profile
    return None


def finding_from(db: DB, row: HistoryEntry) -> Finding | None:
    """The finding in a ``review`` history row, or None for an approval, a
    completion audit, or a review whose worker is unknown."""
    m = _REVIEW.match(row.result or "")
    if not m or not m.group("summary").strip():
        return None
    branch = row.branch or m.group("branch")
    profile = _worker_profile(db, row.repo_root, branch, row.id)
    if not profile:
        return None
    return Finding(row.id, branch, profile, m.group("summary").strip()[:FINDING_CHARS])


def new_findings(db: DB, repo_root: str) -> tuple[list[Finding], int]:
    """The findings the grouping step hasn't seen, oldest first, and the last
    history row id they cover (the new mark)."""
    mark = db.learned_rules_mark(repo_root)
    rows = db.history_after(repo_root, "review", mark)
    found: list[Finding] = []
    last = mark
    for row in rows:
        if len(found) >= MAX_FINDINGS_PER_CALL:
            break
        last = row.id
        f = finding_from(db, row)
        if f:
            found.append(f)
    return found, last


# -- the grouping call ------------------------------------------------------------------


# Text in, text out: one model call. Tests pass a fake.
ModelCall = Callable[[str], str]


@dataclass
class CallResult:
    text: str
    model: str | None = None
    input_tokens: int = 0
    output_tokens: int = 0
    cache_read_tokens: int = 0


PROMPT = """You group code-review findings that keep recurring, so a rule can prevent them.

Each finding below is the summary of a review that asked for changes to a worker's branch \
(one branch = one task), with the worker's profile. Known groups are problems already \
identified; file a finding under one of them when it is the same problem, even if worded \
differently. Otherwise start a new group, or leave the finding out when it is specific to \
its task (a typo, a one-off bug) and no general rule would have prevented it.

For each group give:
- "key": the known group's key, or omit it for a new group
- "title": a few words naming the problem
- "rule": one or two sentences an agent should follow so the problem doesn't happen again
- "findings": the ids of the findings it covers (only the new ones below)
- optionally "deny_patterns" (Python regexes no added line may match), "deny_deps" \
(package names that must not be added or imported) and "require_tests_for" (path globs \
whose changes need a test change in the same diff), only when the rule is exactly that \
mechanical check

Missing feature or regression tests do not justify a blanket require_tests_for
rule: refactors, renames, docs, config, wording and pure glue need no new tests.

Answer with JSON only: {{"groups": [...]}}

Known groups:
{known}

New findings:
{findings}
"""


def build_prompt(findings: list[Finding], known: list[LearnedRule], pooled: list[dict] | None = None) -> str:
    """``pooled``: the repository's finding keys pooled from teammates' machines (Team chat, spec.md
    5.17), given as known groups beside the local ones so the same problem gets the same key."""
    lines = [f"- key {r.key} (profile {r.profile}): {r.title}: {r.rule}" for r in known]
    lines += [f"- key {p['key']} (seen on teammates' machines): {p['summary']}" for p in pooled or []]
    known_text = "\n".join(lines) or "(none)"
    found_text = "\n\n".join(f"[{f.id}] profile {f.profile}, branch {f.branch}:\n{f.text}" for f in findings)
    # The grouping call can leave the machine; findings recorded before
    # history rows were masked still hold whatever the reviewer quoted.
    return mask(PROMPT.format(known=known_text, findings=found_text))


@dataclass
class Group:
    title: str
    rule: str
    findings: list[int]
    key: str | None = None
    checks: dict[str, list[str]] = field(default_factory=dict)


def _strings(value) -> list[str]:
    return [v.strip() for v in value if isinstance(v, str) and v.strip()] if isinstance(value, list) else []


def parse_groups(text: str) -> list[Group]:
    """The model's groups. Tolerates prose or a code fence around the JSON;
    raises LearnedRulesError when there's no usable JSON at all."""
    start, end = text.find("{"), text.rfind("}")
    if start < 0 or end <= start:
        raise LearnedRulesError(f"the grouping step's answer has no JSON: {text[:200]!r}")
    try:
        data = json.loads(text[start:end + 1])
    except ValueError as e:
        raise LearnedRulesError(f"the grouping step's answer isn't valid JSON: {e}") from e
    raw = data.get("groups") if isinstance(data, dict) else None
    if not isinstance(raw, list):
        raise LearnedRulesError("the grouping step's answer has no \"groups\" list")
    groups = []
    for g in raw:
        if not isinstance(g, dict):
            continue
        title, rule = str(g.get("title") or "").strip(), str(g.get("rule") or "").strip()
        ids = [int(i) for i in g.get("findings") or [] if isinstance(i, int) or (isinstance(i, str) and i.isdigit())]
        if not (title or g.get("key")) or not ids:
            continue
        checks = {k: _strings(g.get(k)) for k in CHECK_KEYS}
        groups.append(Group(title=title, rule=rule, findings=ids,
                            key=str(g["key"]) if g.get("key") else None,
                            checks={k: v for k, v in checks.items() if v}))
    return groups


def clean_checks(checks: dict[str, list[str]]) -> dict[str, list[str]]:
    """The checks a rule pack can hold as written: patterns that compile, and
    entries the pack's frontmatter can carry back unchanged."""
    out: dict[str, list[str]] = {}
    for k in CHECK_KEYS:
        items = []
        for item in checks.get(k, []):
            if _frontmatter_item(item) is None:
                continue
            if k == "deny_patterns":
                try:
                    re.compile(item)
                except re.error:
                    continue
            if item not in items:
                items.append(item)
        if items:
            out[k] = items
    return out


LOOPBACK_HOSTS = ("localhost", "127.0.0.1", "::1")


def is_loopback(base_url: str | None) -> bool:
    """Whether ``base_url``'s host is this machine, by the parsed hostname
    (``http://localhost.example.com`` or ``http://x.com/?localhost`` is not)."""
    from urllib.parse import urlsplit

    try:
        host = (urlsplit(base_url or "").hostname or "").lower()
    except ValueError:
        return False
    return host in LOOPBACK_HOSTS


def _repo_defined(name: str, repo_root: str) -> bool:
    from brindle.config import CONFIG_DIR
    from brindle.profiles import profile_source

    source = profile_source(name, repo_root) or ""
    return source.startswith(str(Path(repo_root) / CONFIG_DIR))


def default_call(repo_root: str, db: DB | None = None) -> ModelCall:
    """The grouping step's model call: the repo's ``learned_rules_profile``,
    else the first local (native, loopback) profile whose server answers,
    else Claude Code's cheapest model. Its usage is recorded as a
    ``learned_rules`` history row, so it counts in the spend reports.

    The call runs unattended (after a review, in the background) and sends
    review findings and, for a native profile, its API key: so a native
    profile defined by the repo itself (a cloned repo's committed
    .brindle/agents) is only used when its endpoint is this machine. A
    remote endpoint has to come from your own or brindle's profiles."""
    from brindle import providers
    from brindle.config import load_repo_config
    from brindle.profiles import load_profile, profile_names

    cfg = load_repo_config(repo_root)
    chosen = None
    if cfg.learned_rules_profile:
        try:
            chosen = load_profile(cfg.learned_rules_profile, repo_root)
        except KeyError as e:
            raise LearnedRulesError(f"learned_rules_profile: {e}") from e
        if chosen.provider == "native" and not is_loopback(chosen.base_url) \
                and _repo_defined(chosen.name, repo_root):
            raise LearnedRulesError(
                f"learned_rules_profile {chosen.name!r} is defined in this repo and points at "
                f"{chosen.base_url}: the grouping step only sends findings off this machine "
                "through a profile in ~/.brindle/agents or a built-in one")
    else:
        from brindle.local_setup import memory_problem
        from brindle.native import runner

        for name in profile_names(repo_root):
            try:
                p = load_profile(name, repo_root)
            except Exception:  # noqa: BLE001 -- a broken profile is just not a candidate
                continue
            if p.provider != "native" or not is_loopback(p.base_url):
                continue
            try:
                if runner.probe(runner.endpoint_for(p), timeout=2.0)[0]:
                    # A model that doesn't fit would reload under memory pressure: use Claude.
                    if why := memory_problem(p):
                        log.info("grouping step skips %s: %s", p.name, why)
                        continue
                    chosen = p
                    break
            except ValueError:
                continue

    if chosen is not None and chosen.provider == "native":
        from brindle.native import runner
        from brindle.native.client import Client

        endpoint = runner.endpoint_for(chosen)

        def native(prompt: str) -> str:
            reply = Client(endpoint).complete(None, [{"role": "user", "content": prompt}], [])
            _record(db, repo_root, chosen.name, CallResult(
                reply.text, reply.model or endpoint.model, reply.usage.input_tokens,
                reply.usage.output_tokens, reply.usage.cache_read_tokens))
            return reply.text

        return native
    if chosen is not None and chosen.provider != "claude":
        raise LearnedRulesError(f"learned_rules_profile {chosen.name!r} uses the {chosen.provider} "
                                "provider; the grouping step runs on a native or claude profile")
    model = (chosen.model if chosen else None) or "haiku"   # Claude's cheapest model
    profile_name = chosen.name if chosen else "claude"

    def claude(prompt: str) -> str:
        from brindle import spawn
        from brindle.model_access import NO_TOOLS

        binary = providers.claude_binary()
        # Review findings are text brindle doesn't control: no tools, and no
        # MCP servers for a call that only groups them. In a session of its
        # own, so a timeout stops everything the CLI started, and anything it
        # leaves running once it has answered is stopped too (reap).
        argv = [binary, "-p", "--output-format", "json", "--model", model, *NO_TOOLS]
        try:
            proc = spawn.read(argv, input=prompt, timeout=CALL_TIMEOUT, cwd=repo_root, reap=True,
                              to_its_end=True)
        except (OSError, subprocess.SubprocessError, spawn.Busy) as e:
            raise LearnedRulesError(f"the grouping step's claude call failed: {e}") from e
        if proc.returncode != 0:
            raise LearnedRulesError(f"the grouping step's claude call failed: {proc.stderr.strip()[:300]}")
        result = CallResult(proc.stdout, model)
        try:
            data = json.loads(proc.stdout)
            result.text = str(data.get("result") or "")
            for name, u in (data.get("modelUsage") or {}).items():
                if isinstance(u, dict):
                    result.model = name
                    result.input_tokens += int(u.get("inputTokens") or 0)
                    result.output_tokens += int(u.get("outputTokens") or 0)
                    result.cache_read_tokens += int(u.get("cacheReadInputTokens") or 0)
        except (ValueError, AttributeError, TypeError):
            pass
        _record(db, repo_root, profile_name, result)
        return result.text

    return claude


def _record(db: DB | None, repo_root: str, profile: str, result: CallResult) -> None:
    """The grouping call's usage, as a history row (no agent: nothing to diff against)."""
    try:
        from brindle import history
        from brindle.usage import Usage

        usage = Usage(result.input_tokens, result.output_tokens, result.cache_read_tokens, 0, result.model)
        history.record(db or DB(), repo_root, "learned_rules", profile=profile,
                       task="group recurring review findings", result=result.text, usage=usage)
    except Exception:  # noqa: BLE001 -- accounting must not fail the call
        log.exception("brindle: couldn't record the learned-rules call")


# -- refresh: group new findings, update the groups --------------------------------------


def make_key(profile: str, title: str) -> str:
    norm = re.sub(r"[^a-z0-9]+", " ", title.lower()).strip()
    return hashlib.sha1(f"{profile}\0{norm}".encode()).hexdigest()[:8]


def _ids(text: str) -> list:
    try:
        value = json.loads(text or "[]")
    except ValueError:
        return []
    return value if isinstance(value, list) else []


def repeats(repo_root: str) -> int:
    from brindle.config import load_repo_config

    try:
        n = int(load_repo_config(repo_root).learned_rules_repeats)
    except (TypeError, ValueError):
        return DEFAULT_REPEATS
    return max(1, n)


def task_count(rule: LearnedRule) -> int:
    return len(_ids(rule.branches))


def checks_of(rule: LearnedRule) -> dict[str, list[str]]:
    try:
        data = json.loads(rule.checks or "{}")
    except ValueError:
        return {}
    return {k: _strings(data.get(k)) for k in CHECK_KEYS if _strings(data.get(k))} if isinstance(data, dict) else {}


@dataclass
class Refresh:
    called: bool                    # whether the model was asked
    findings: int                   # new findings it was given
    suggested: list[LearnedRule]    # groups that became suggestions this time


def refresh(db: DB, repo_root: str, call: ModelCall | None = None) -> Refresh:
    """Group the findings not seen yet (one model call, none when there are
    no new findings) and update the groups. Raises LearnedRulesError without
    the entitlement or when the call or its answer fails; the findings then
    stay unseen, for the next refresh."""
    require_entitled()
    findings, last = new_findings(db, repo_root)
    if not findings:
        if last != db.learned_rules_mark(repo_root):
            db.set_learned_rules_mark(repo_root, last)
        return Refresh(False, 0, [])
    known = db.learned_rules(repo_root)
    team = _team(db, repo_root)
    pooled = team.pooled() if team else []
    call = call or default_call(repo_root, db)
    groups = parse_groups(call(build_prompt(findings, known, pooled)))
    pooled_keys = {p["key"] for p in pooled}
    filed: list[tuple[Finding, str, str | None]] = []   # each finding, its group's key, the pooled key it matched

    by_id = {f.id: f for f in findings}
    by_key = {r.key: r for r in known}
    threshold = repeats(repo_root)
    touched: dict[str, LearnedRule] = {}
    now = time.time()
    used: set[int] = set()
    for g in groups:
        base = by_key.get(g.key) if g.key else None
        matched = g.key if g.key in pooled_keys else None
        if matched and not g.title:
            g.title = next(p["summary"] for p in pooled if p["key"] == matched)[:120]
        title = (base.title if base else g.title) or g.title
        rule_text = (base.rule if base else g.rule) or g.title
        checks = checks_of(base) if base else clean_checks(g.checks)
        for fid in g.findings:
            f = by_id.get(fid)
            if f is None or fid in used:
                continue          # not one of the new findings, or already filed under another group
            used.add(fid)
            # Groups are per profile: the same problem in another profile's work
            # is its own group (with its own key, so a rejection there sticks too).
            key = base.key if base and base.profile == f.profile else make_key(f.profile, title)
            r = touched.get(key) or db.get_learned_rule(repo_root, key) or LearnedRule(
                repo_root=repo_root, key=key, profile=f.profile, title=title, rule=rule_text,
                checks=json.dumps(checks) if checks else None, findings="[]", branches="[]",
                status="forming", created_at=now)
            ids, branches = _ids(r.findings), _ids(r.branches)
            if f.id not in ids:
                ids.append(f.id)
            if f.branch not in branches:
                branches.append(f.branch)
            r.findings, r.branches = json.dumps(ids), json.dumps(branches)
            touched[key] = r
            filed.append((f, key, matched))
    suggested = []
    for r in touched.values():
        if r.status == "forming" and task_count(r) >= threshold:
            r.status = "pending"
            suggested.append(r)
        db.save_learned_rule(r)
    db.set_learned_rules_mark(repo_root, last)
    if team is not None:
        try:
            team.upload([(f, touched[key], matched) for f, key, matched in filed])
            team.push_index()           # a pack edited since the last push
        except Exception:  # noqa: BLE001 -- sharing with the team never fails the local grouping
            log.warning("brindle: couldn't upload review findings to Team chat", exc_info=True)
    return Refresh(True, len(findings), suggested)


def suggestions(db: DB, repo_root: str) -> list[LearnedRule]:
    """The pending suggestions, plus any forming group that has reached the
    threshold since (the threshold was lowered)."""
    threshold = repeats(repo_root)
    out = []
    for r in db.learned_rules(repo_root):
        if r.status == "forming" and task_count(r) >= threshold:
            r.status = "pending"
            db.save_learned_rule(r)
        if r.status == "pending":
            out.append(r)
    return out


def find(db: DB, repo_root: str, key: str) -> LearnedRule:
    matches = [r for r in db.learned_rules(repo_root) if r.key.startswith(key)] if key else []
    if len(matches) != 1:
        raise LearnedRulesError(f"no learned rule {key!r} here" if not matches
                                else f"{key!r} matches several rules: give more of the key")
    return matches[0]


def reject(db: DB, repo_root: str, key: str) -> LearnedRule:
    """Remember that the person doesn't want this rule: it isn't proposed again."""
    require_entitled()
    r = find(db, repo_root, key)
    if r.status == "accepted":
        raise LearnedRulesError(f"rule {r.key} was accepted: remove it from "
                                ".brindle/rules/learned.md instead")
    r.status, r.decided_at = "rejected", time.time()
    db.save_learned_rule(r)
    return r


def accept(db: DB, repo_root: str, key: str, checkout: str | None = None) -> tuple[LearnedRule, Path]:
    """Add the rule to ``.brindle/rules/learned.md`` in ``checkout``, the
    checkout to commit it from (default ``repo_root``, the main one, which the
    rule is filed under either way). Where git ignores that file there, it goes
    to the main checkout: nothing would ever commit it from the worktree."""
    require_entitled()
    r = find(db, repo_root, key)
    if r.status == "accepted":
        raise LearnedRulesError(f"rule {r.key} is already in .brindle/rules/learned.md")
    from brindle import git
    from brindle.profiles import learned_pack_path

    # An ignored file in a linked worktree shows as clean and goes when the worktree does.
    if checkout and git.ok(["check-ignore", "-q", str(learned_pack_path(checkout))], checkout):
        checkout = None
    path = write_rule(checkout or repo_root, r)
    r.status, r.decided_at = "accepted", time.time()
    db.save_learned_rule(r)
    push_index_quietly(db, repo_root)
    return r, path


# -- .brindle/rules/learned.md ------------------------------------------------------------


PACK_DESCRIPTION = "Rules learned from repeated review findings (`brindle rules suggest`)"


def _frontmatter_item(item: str) -> str | None:
    """An item in the reader's inline/block grammar, or None if not one line."""
    if not item or "\n" in item or "\r" in item or "---" in item or item != item.strip():
        return None
    if any(c in item for c in "[],#'\"\\"):
        return '"' + item.replace("\\", "\\\\").replace('"', '\\"') + '"'
    return item


def _one_line(text: str) -> str:
    return " ".join(text.split())


_REPORT_MARKS = re.compile(r"(?:[\w.-]+/){2,}[\w.-]+|[\w-]+\.(?:py|tsx?|jsx?|md|go|rs|json|ya?ml)\b|:\d+\b")


def _reads_as_guidance(text: str) -> bool:
    """False for wording that names a location (a path, a file, a line): that is a one-off report, not
    guidance for next time."""
    return not _REPORT_MARKS.search(text)


def _copies(rule_text: str, finding: str) -> bool:
    """Whether a group's rule quotes a finding's own words (normalised), which makes it the report itself."""
    rule, words = _norm(rule_text), _norm(finding)
    return len(rule) >= 20 and rule in words


def _summary(title: str, rule_text: str) -> str | None:
    """``Rule for next time: <title>. <rule>`` within SUMMARY_CHARS. The title is capped, and the rule is
    filled in whole words into the room left, so a long first sentence can't push it out. None when no
    word of the rule fits."""
    head = mask(f"Rule for next time: {_words(mask(_one_line(title)), TITLE_CHARS)}.") + " "
    body = _words(mask(_one_line(rule_text)), SUMMARY_CHARS - len(head))
    return head + body if body else None


def _words(text: str, limit: int) -> str:
    """The whole words of ``text`` that fit in ``limit`` characters, in order; never a word cut in two."""
    out = ""
    for word in text.split():
        grown = f"{out} {word}" if out else word
        if len(grown) > limit:
            break
        out = grown
    return out


_pack_lock = threading.Lock()


@contextmanager
def _pack_writer(repo_root: str) -> Iterator[Path]:
    """Serialize CLI and daemon writers on a stable lock separate from the replaced pack."""
    from brindle import filelock
    from brindle.config import brindle_home
    from brindle.profiles import learned_pack_path

    path = learned_pack_path(repo_root)
    name = hashlib.sha256(os.fsencode(path.parent.resolve() / path.name)).hexdigest()
    with _pack_lock, filelock.locked(brindle_home() / "locks" / f"learned-{name}.lock"):
        yield path


def _replace_file(path: Path, data: bytes) -> None:
    """``data`` as ``path``'s whole content, or the old file untouched: written to a file of its own in the
    same folder, then moved over it, so a full disk or a stop mid-write never leaves half a pack."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = str(path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp"))      # its own name, never shared
    try:
        with open(tmp, "xb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        if path.exists():
            shutil.copymode(path, tmp)
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


def write_rule(repo_root: str, r: LearnedRule) -> Path:
    """Add ``r`` to learned.md: its text as an entry of the pack's prose, its
    mechanical checks merged into the pack's frontmatter lists."""
    with _pack_writer(repo_root) as path:
        _write_rule(path, r)
        return path


def _write_rule(path: Path, r: LearnedRule, replaces: str | None = None) -> str:
    """Write and return the new bullet, replacing the entry for ``replaces`` in the same write."""
    from brindle.profiles import _frontmatter, _list, _without_comment

    old = path.read_bytes().decode("utf-8") if path.is_file() else ""
    eol = "\r\n" if "\r\n" in old else "\n"
    meta, body = _frontmatter(old.replace("\r\n", "\n"))
    lists = {k: list(_list(meta.get(k)) or []) for k in CHECK_KEYS}
    new: dict[str, list[str]] = {}
    for k, items in checks_of(r).items():
        for item in items:
            quoted = _frontmatter_item(item)
            if item not in lists[k] and quoted is not None and quoted not in new.get(k, []):
                new.setdefault(k, []).append(quoted)
    when = time.strftime("%Y-%m-%d", time.localtime())
    entry = (f"- {_one_line(r.rule)} (learned {when} from {task_count(r)} reviews of "
             f"{r.profile} work: {_one_line(r.title)}; rule {r.key})")
    if replaces:
        # Team suggestions change a prose bullet. Keep its section and its own line ending.
        match = re.search(rf"^- [^\r\n]*; rule {re.escape(replaces)}\)[ \t]*(?=\r?$)", old, re.M)
        if match:
            _replace_file(path, (old[:match.start()] + entry + old[match.end():]).encode("utf-8"))
            return entry
    if meta or old.startswith("---"):
        # splice into the pack's own text: its comments and layout stay as written
        m = re.match(r"(---[^\n]*\n)(.*?)(^---[ \t\r]*$)(.*)", old, re.S | re.M)
        assert m is not None                      # _frontmatter would have raised
        opening, header, fence, rest = m.groups()
        lines = header.splitlines(keepends=True)
        if lines and not lines[-1].endswith("\n"):
            lines[-1] += eol
        for k, items in new.items():
            at = next((i for i, ln in enumerate(lines)
                       if re.match(rf"{k}[ \t]*:", ln)), None)
            if at is None:
                lines.extend([f"{k}:{eol}", *(f"  - {i}{eol}" for i in items)])
                continue
            if re.match(rf"{k}[ \t]*:[ \t]*(#.*)?\r?\n?$", lines[at]) is None:
                # an inline list (`k: [a, b]`): grow it in place, comment and spacing kept
                body_line = lines[at].rstrip("\r\n")
                le = lines[at][len(body_line):]
                prefix, colon, value = body_line.partition(":")
                raw = prefix + colon + _without_comment(value)
                main = raw.rstrip()
                gap = body_line[len(main):]
                if value.lstrip().startswith("[") and main.endswith("]"):
                    inner = main[:-1].rstrip()
                    padding = main[len(inner):-1]
                    lines[at] = inner + ("" if inner.endswith("[") else ", ") + ", ".join(items) + padding + "]" + gap + le
                else:
                    lines[at] = main + ", " + ", ".join(items) + gap + le
                continue
            end = at + 1
            for i in range(at + 1, len(lines)):
                if re.match(r"\s+-", lines[i]):
                    end = i + 1
                elif lines[i].strip() and not lines[i].lstrip().startswith("#"):
                    break
            lines[end:end] = [f"  - {i}{eol}" for i in items]
        text = opening + "".join(lines) + fence + rest.rstrip() + eol + entry + eol
    else:
        header_lines = ["name: learned", f"description: {PACK_DESCRIPTION}"]
        for k, items in new.items():
            header_lines.append(f"{k}:")
            header_lines.extend(f"  - {i}" for i in items)
        body = old.strip() or "Rules brindle learned from review findings that kept recurring in this repo:"
        text = "---\n" + "\n".join(header_lines) + "\n---\n" + body + "\n" + entry + "\n"
    _replace_file(path, text.encode("utf-8"))
    return entry


# -- for the supervisor ---------------------------------------------------------------------


def notes(db: DB, repo_root: str) -> list[str]:
    """One line per pending suggestion, for the supervisor's get_progress.
    Nothing without the entitlement, and never raises."""
    try:
        if not entitled():
            return []
        return [f"learned rule suggested ({task_count(r)} tasks of {r.profile} work got the same "
                f"review finding: {r.title}): \"{_one_line(r.rule)}\". Ask the user whether to add it "
                f"(`brindle rules accept {r.key}`) or not (`brindle rules reject {r.key}`)"
                for r in suggestions(db, repo_root)]
    except Exception:  # noqa: BLE001 -- a side note must never fail get_progress
        log.exception("brindle: couldn't read learned-rule suggestions")
        return []


def refresh_later(repo_root: str) -> None:
    """A review just asked for changes: group the new findings in a detached
    helper (``brindle _learn-rules``), so the supervisor's next get_progress
    can carry a suggestion. Only with the entitlement; never raises."""
    try:
        if not entitled():
            return
        from brindle import spawn
        from brindle.providers import brindle_invocation

        spawn.detach([*brindle_invocation(), "_learn-rules", repo_root])
    except Exception:  # noqa: BLE001
        log.exception("brindle: couldn't start the learned-rules refresh")


# -- Team chat (card r2): pooled findings and the rules index ---------------------------------------
# docs/design/team-chat/spec.md 5.17 and server.md "Settle 7". Only with Team chat on for the signed-in
# account on this machine (its device cache holds the person); nothing for a repository with no
# address, and nothing from a private session's branch.

FINDINGS_PER_CALL = 50
SUMMARY_CHARS = 500
TITLE_CHARS = 120
INDEX_TEXT = 4000


def finding_key(address: str, anchor: str) -> str:
    """The pooled key of a problem: the same on every machine that sees it (spec.md 5.17)."""
    return hashlib.sha256(f"v1\0{address}\0{anchor}".encode()).hexdigest()[:32]


def _norm(title: str) -> str:
    return re.sub(r"[^a-z0-9]+", " ", title.lower()).strip()


def anchor_of(rule: LearnedRule) -> str:
    """A group with a mechanical check, or an accepted rule, is anchored on its rule id; any other on
    its normalised title."""
    if rule.status == "accepted" or checks_of(rule):
        return f"rule:{rule.key}"
    return f"title:{_norm(rule.title)}"


_REVIEWED_IN = re.compile(r"^Review of (?P<branch>\S+) \(workspace (?P<ws>\S+)\)")


@contextmanager
def _shareable(db: DB, ids: set[int], org: str) -> Iterator[set[int]]:
    """The ids, of the findings' history rows ``ids``, of those known to come from a session that isn't
    private. Each is traced from its own review: the reviewer that wrote it, else the agents of the
    workspace it names, as long as that workspace (and agent) already existed when it was written. A
    workspace id and a branch name are reused by later sessions, so a branch alone says nothing about a
    review's owner. A finding whose owner can't be traced (its workspace removed since, a lead gone from
    the chain, its row pruned) is not shareable. A session that started while Team chat was off for
    ``org``, and that the person hasn't shared for its current activation, is private without a switch, as
    the session uploader holds it (``session_log.started_before_chat``), finished or not, chat row or not."""
    from brindle import chat_cache
    from brindle.pro import session_log

    agents = {r["id"]: r for r in db.conn.execute(
        "SELECT id, parent_id, workspace_id, created_at FROM agents")}
    workspaces = {r["id"]: r for r in db.conn.execute("SELECT id, branch, created_at FROM workspaces")}
    written = db.conn.execute(
        "SELECT id, agent_id, ts, branch, result FROM history WHERE id IN (SELECT value FROM json_each(?))",
        (json.dumps(sorted(ids)),)).fetchall()

    def lineage(agent_id: str) -> set[str] | None:
        """Every agent up to the root, or None for a missing ancestor or loop."""
        node, seen = agent_id, set()
        while node not in seen:
            seen.add(node)
            a = agents.get(node)
            if a is None:
                return None
            if a["parent_id"] is None:
                return seen
            node = a["parent_id"]
        return None

    owners: dict[int, set[str]] = {}
    for row in written:
        traced = [row["agent_id"]] if row["agent_id"] in agents else []
        m = _REVIEWED_IN.match(row["result"] or "")
        ws = workspaces.get(m.group("ws")) if m else None
        branch = row["branch"] or (m.group("branch") if m else None)
        if ws is not None and ws["branch"] == branch and ws["created_at"] <= row["ts"]:
            traced += [a["id"] for a in agents.values()
                       if a["workspace_id"] == ws["id"] and a["created_at"] <= row["ts"]]
        nodes = set()
        for agent_id in traced:
            path = lineage(agent_id)
            if path is None:
                break
            nodes.update(path)
        else:
            if nodes:
                owners[row["id"]] = nodes

    # Hold the switches from the privacy read through this batch's dispatch. This runs in the detached
    # ``brindle _learn-rules`` helper, so they are held across processes: a thread lock alone would let
    # the daemon's or the CLI's switch commit between the read and the upload.
    nodes = {node for path in owners.values() for node in path}
    with session_log.privacy_locks(db, nodes):
        on_since = chat_cache.person(db, org, "on_since")
        private = set()
        for node in nodes:
            found = session_log.row(db, node)
            a = agents[node]
            if (found and found["private"]) or (a["parent_id"] is None and session_log.started_before_chat(
                    found, org, on_since, a["created_at"])):
                private.add(node)
        yield {fid for fid, path in owners.items() if path.isdisjoint(private)}


class Team:
    """The machine's part of pooled findings and the rules index for one repository."""

    def __init__(self, db: DB, repo_root: str, address: str, api, sub: str) -> None:
        self.db, self.repo_root, self.address, self.api = db, repo_root, address, api
        self.org, self.sub = api.org, sub       # the verified account this Team was made for

    def linked(self) -> bool:
        """Whether the verified account this Team was made for is still the one signed in here and the
        one the cache is for, and a live channel of its org still links the repository: read again before
        each call that reads or sends, since a grouping's model call can outlast the link or the sign-in
        (another member of the same org included)."""
        from brindle import chat_cache

        return _same_account(self.db, self.org, self.sub) and chat_cache.repo_linked(
            self.db, self.org, self.address)

    def pooled(self) -> list[dict]:
        """The keys teammates' machines have already pooled for this repository (request R1); empty
        when the server can't be asked, or the repository is no longer linked."""
        if not self.linked():
            return []
        try:
            got = self.api.findings(self.address).get("findings") or []
        except Exception:  # noqa: BLE001 -- the grouping goes on with the local groups alone
            log.debug("brindle: couldn't read the pooled findings", exc_info=True)
            return []
        return [{"key": f["key"], "summary": _words(_one_line(str(f.get("summary") or "")), SUMMARY_CHARS)}
                for f in got if isinstance(f, dict) and isinstance(f.get("key"), str)
                and re.fullmatch(r"[0-9a-f]{16,64}", f["key"])]

    def upload(self, filed: list[tuple[Finding, LearnedRule, str | None]]) -> int:
        """Upload the findings the grouping filed under a group, 50 a call: ``{key, branch, summary,
        seen_at}``, only those known to come from a session that isn't private, and only while the
        repository is still linked (checked before each call). Returns how many were sent. A group's title and rule were worded from findings beyond its own: the grouping copies one
        wording to a group per profile, and a later match carries an existing group's wording to another
        profile's. So the wording's sources are the findings of every group in the repository with the
        same title, as titles are saved (masked). The summary is the group's title and rule, phrased as
        guidance for next time, and only when every one of those sources is known to be shareable. A
        finding whose group can't be traced, or whose wording came from a finding that isn't shareable, is
        not sent at all: its own words are never sent, since they can carry a private session's detail
        (paths, branch names, a one-off report) and the group's wording is the only text that reads as a
        rule."""
        def as_saved(title: str) -> str:
            return _norm(mask(title or ""))   # saved titles are masked: mask both sides so they compare alike

        saved = {r.key: r for r in self.db.learned_rules(self.repo_root)}
        worded: dict[str, set[int]] = {}
        for r in saved.values():
            worded.setdefault(as_saved(r.title), set()).update(i for i in _ids(r.findings) if isinstance(i, int))
        grouped: dict[int, set[int] | None] = {}
        for f, rule, _matched in filed:
            own = saved.get(rule.key)
            grouped[f.id] = None if own is None else (
                worded.get(as_saved(own.title), set()) | worded.get(as_saved(rule.title), set())
                | {i for i in _ids(rule.findings) if isinstance(i, int)} | {f.id})
        texts: dict[str, list[str]] = {}       # each group's findings' own words, to refuse a rule that quotes them
        for f, rule, _matched in filed:
            texts.setdefault(rule.key, []).append(f.text)
        sent = 0
        for start in range(0, len(filed), FINDINGS_PER_CALL):
            batch = filed[start:start + FINDINGS_PER_CALL]
            ids: set[int] = set()
            for f, _, _ in batch:
                ids.update(grouped[f.id] or {f.id})
            with _shareable(self.db, ids, self.org) as shareable:
                rows = []
                for f, rule, matched in batch:
                    sources = grouped[f.id]
                    if f.id not in shareable or sources is None or not sources <= shareable:
                        continue
                    guided = bool(rule.rule) and _reads_as_guidance(rule.title) and _reads_as_guidance(rule.rule)
                    quoted = any(_copies(rule.rule, text) for text in texts.get(rule.key, []))
                    summary = _summary(rule.title, rule.rule) if guided and not quoted else None
                    if summary is None:
                        continue
                    rows.append({"key": matched or finding_key(self.address, anchor_of(rule)), "branch": f.branch,
                                 "summary": summary, "seen_at": int(time.time())})
                if not rows:
                    continue
                if not self.linked():
                    break
                self.api.upload_findings(self.address, rows)
                sent += len(rows)
        return sent

    def push_index(self) -> bool:
        """Push the repository's read-only rules index when its content changed and the repository is
        still linked when it is sent (read after the index is built, which can outlast the link): True
        when sent."""
        from brindle import chat_cache

        if not self.linked():
            return False
        index = rules_index(self.repo_root, self.address)
        org = self.org
        if chat_cache.person(self.db, org, f"index:{self.address}") == index["hash"]:
            return False
        if not self.linked():
            return False
        self.api.push_index(index)
        chat_cache.set_person(self.db, org, f"index:{self.address}", index["hash"])
        return True


def _same_account(db: DB, org: str, sub: str) -> bool:
    """Whether the verified signed-in account is still ``(org, sub)`` and the chat cache of ``org`` is
    still that subject's. A sign-in that can't be read, or anything unknown, is not the same account."""
    from brindle import chat_cache
    from brindle.pro import chat_link

    try:
        return (chat_link.signed_in_account() == (org, sub)
                and (chat_cache.person(db, org, "me") or {}).get("sub") == sub)
    except Exception:  # noqa: BLE001 -- unknown is not the same account: nothing is read or sent
        log.debug("brindle: couldn't confirm the Team chat account", exc_info=True)
        return False


def _team(db: DB, repo_root: str, api=None) -> Team | None:
    """The repository's Team, bound to the verified signed-in org and subject, or None: Team chat off or
    signed out here, a cache that is another member's, no address, or no live channel of the org that
    links the repository (findings and the index go only where the person linked it)."""
    from brindle import chat_cache

    try:
        from brindle.pro import chat_link

        account = chat_link.signed_in_account()
        if not account:
            return None
        org, sub = account
        if api is not None and api.org != org:
            return None
        if not _same_account(db, org, sub):
            return None
        if api is None:
            api = chat_link.ChatApi(org)
            api.pinned_sub = sub        # its calls go out with this subject's credentials or not at all
        address = chat_cache.repo_address(repo_root)
        if not chat_cache.repo_linked(db, org, address):
            return None
    except Exception:  # noqa: BLE001 -- sharing with the team never fails the local grouping
        log.debug("brindle: no Team chat for %s", repo_root, exc_info=True)
        return None
    return Team(db, repo_root, address, api, sub)


def _index_packs(repo_root: str) -> Iterator[tuple[Path, str]]:
    """Discover names with rglob, but open every component from the checkout without following links."""
    from brindle import safe_dir
    from brindle.config import CONFIG_DIR

    folder = Path(repo_root) / CONFIG_DIR / "rules"
    with ExitStack() as stack:
        try:
            root = stack.enter_context(safe_dir.open_root(repo_root))
            config = stack.enter_context(root.child(CONFIG_DIR))
            packs = stack.enter_context(config.child("rules"))
            paths = sorted(folder.rglob("*.md"))
        except OSError:
            return
        for path in paths:
            relative = path.relative_to(folder)
            try:
                with ExitStack() as parents:
                    parent = packs
                    for part in relative.parent.parts:
                        parent = parents.enter_context(parent.child(part))
                    if not stat.S_ISREG(parent.lstat(path.name).st_mode):
                        continue
                    fd = parent.open(path.name, os.O_RDONLY | getattr(os, "O_NONBLOCK", 0))
                    with os.fdopen(fd, encoding="utf-8") as stream:
                        if stat.S_ISREG(os.fstat(fd).st_mode):
                            yield relative, stream.read()
            except (OSError, ValueError):
                continue


def rules_index(repo_root: str, address: str) -> dict:
    """``{"repo", "hash", "rules"}``: the repository's rule packs and its learned rules, masked, for
    the server's read-only index (``PUT …/chat/repos/index``)."""
    from brindle.profiles import CONFIG_DIR, LEARNED_PACK, _frontmatter

    rules: list[dict] = []
    for path, text in _index_packs(repo_root):
        name = path.with_suffix("").as_posix()
        try:
            _meta, body = _frontmatter(text)
        except ValueError:
            continue
        if name != LEARNED_PACK:
            if body.strip():
                rules.append({"id": name[:200], "source": "pack", "text": mask(body.strip())[:INDEX_TEXT],
                              "where": f"{CONFIG_DIR}/rules/{name}.md"})
            continue
        for line in body.splitlines():
            if not line.startswith("- "):
                continue
            text = line[2:].strip()
            key = re.search(r"rule (\w+)\)$", text)
            reviews = re.search(r"from (\d+) reviews", text)
            rules.append({"id": key.group(1) if key else hashlib.sha1(text.encode()).hexdigest()[:8],
                          "source": "learned", "text": mask(text)[:INDEX_TEXT],
                          **({"reviews": int(reviews.group(1))} if reviews else {})})
    digest = hashlib.sha256(json.dumps({"repo": address, "rules": rules}, sort_keys=True).encode()).hexdigest()
    return {"repo": address, "hash": digest, "rules": rules}


def _restore_team_rule(db: DB, repo_root: str, written: bytes, prior: bytes | None) -> None:
    """Undo this entry's write only while the pack still contains the exact line we wrote."""
    with _pack_writer(repo_root) as path:
        if not path.is_file():
            return
        lines = path.read_bytes().splitlines(keepends=True)
        for i, line in enumerate(lines):
            if line.rstrip(b"\r\n") == written:
                lines[i] = prior + line[len(written):] if prior is not None else b""
                break
        else:
            return
        _replace_file(path, b"".join(lines))
    push_index_quietly(db, repo_root)


def write_team_rule(db: DB, repo_root: str, suggestion: str, text: str, reviews: int = 0) -> Path:
    path, _ = write_team_rule_entry(db, repo_root, suggestion, text, reviews)
    return path


def write_team_rule_entry(db: DB, repo_root: str, suggestion: str, text: str,
                          reviews: int = 0) -> tuple[Path, Callable[[], None] | None]:
    """A suggestion a person added with scope ``repo``: written to learned.md for them to commit
    (never committed or pushed here), then the index pushed. Safe to run again for the same suggestion:
    its entry is named by the whole id. One already in the pack with this text is left as it is (a replay
    after a stop between the write and the daemon's record of it); with other text (added again after an
    Undo, or from another channel) it is replaced. Return the pack path and, if changed, a callback
    that restores the prior entry on a definitive refusal."""
    now = time.time()
    r = LearnedRule(repo_root=repo_root, key=suggestion, profile="team", title="suggested in Team chat",
                    rule=text, checks=None, findings="[]", branches=json.dumps(list(range(max(0, reviews)))),
                    status="accepted", created_at=now, decided_at=now)
    restore = None
    with _pack_writer(repo_root) as path:
        lines = path.read_bytes().splitlines() if path.is_file() else []
        suffix = f"; rule {suggestion})".encode()
        prior = next((line for line in lines if line.startswith(b"- ") and line.rstrip(b" \t").endswith(suffix)), None)
        if prior is None or not prior.startswith(f"- {_one_line(text)} (learned ".encode()):
            written = _write_rule(path, r, replaces=suggestion)
            restore = partial(_restore_team_rule, db, repo_root, written.encode(), prior)
    push_index_quietly(db, repo_root)
    return path, restore


def written_team_rule(repo_root: str, suggestion: str) -> Path | None:
    """The learned pack of this checkout, if it holds the suggestion's rule."""
    from brindle.profiles import learned_pack_path

    path = learned_pack_path(repo_root)
    return path if path.is_file() and f"; rule {suggestion})" in path.read_text(encoding="utf-8") else None


def push_index_quietly(db: DB, repo_root: str, api=None) -> bool:
    """:meth:`Team.push_index` for a repository whose rules just changed; never raises."""
    try:
        team = _team(db, repo_root, api)
        return team.push_index() if team else False
    except Exception:  # noqa: BLE001 -- the local rule stands whatever the server says
        log.warning("brindle: couldn't push the rules index to Team chat", exc_info=True)
        return False
