"""Person authorization for explicit built-in model choices at agent entry points.

Each sentence is one instruction. A negation can withdraw the model it
governs, so "Use Sonnet, not Opus" withdraws Opus. An uncertain sentence
grants nothing. A separate, affirmative sentence such as "Use Sonnet" can
authorize the choice. Only a short list of filler words may come between the
directive and the model name. A request for the model's output, such as "Use
the Opus summary", grants nothing. The person can type "Use Opus" instead.
"""
from __future__ import annotations

import os
import re
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path

from brindle import config, model_names, paths, profiles, repos, visual_offers, visuals
from brindle.db import DB, Milestone

REQUESTED = "Requested by the person"

_SENTENCE = re.compile(r"(?<=[.!?…？！。])\s+|\n+")
_WITHDRAW = re.compile(r"n['’]t\b|\b(?:(?:don|doesn|didn|shouldn|wouldn|couldn|can|won|mustn|needn|"
                       r"aren|isn|wasn|weren|haven|hasn|hadn|ain)t|"
                       r"not|never|no|stop|avoid|without|cannot|quit|skip|refuse|forget|drop|ditch|cancel|remove|except|"
                       r"instead\s+of|rather\s+than|other\s+than|anything\s+but|away\s+from)\b", re.I)
_LEAD = r"(?:(?:please|ok|okay|yes|now|actually|just|and|also|then|let['’]s)[\s,]+)*"
_DO_NOT = (r"(?:don['’]?t|shouldn['’]?t|won['’]?t|aren['’]?t|"
           r"do\s+not|should\s+not|will\s+not|are\s+not|never|not(?:\s+to)?)")
_STOP_USING = re.compile(
    r"\b(?:(?:" + _DO_NOT + r"\s+(?:(?:ever|going\s+to)\s+)*|"
    + _DO_NOT + r"\s+want\s+(?:(?:you\s+)?to\s+)?)"
    r"(?:use|pick|choose|run|switch\s+to)|" + _DO_NOT + r"\s+want|"
    r"(?:stop|quit)\s+using|avoid(?:\s+using)?|drop|ditch|use\s+anything\s+but)"
    r"\s+(?:(?:the|claude|gpt)\s+)*$", re.I)
_BARE_REFUSAL = re.compile(_LEAD + r"(?:no(?:\s+more)?|not)\s+(?:(?:claude|gpt)\s+)?", re.I)
_REFUSAL_END = re.compile(r"(?:\s+(?:please|anymore|again|for\s+now|from\s+now\s+on))?"
                          r"\s*(?:,.*|[.!]*)", re.I)
_NOT_THIS_MODEL = re.compile(r"(?:(?:,\s*|\band\s+)(?:not|no)\s+(?:with\s+)?|"
                             r"\binstead\s+of\s+)$", re.I)
_MODEL_LIST_LINK = re.compile(r"\s*,?\s+(?:and|or)\s+(?:(?:claude|gpt)\s+)?", re.I)
_WITHDRAW_UNSURE = re.compile(r"\b(?:if|unless|maybe|perhaps|wonder|whether|why|which|"
                              r"suggested|quoted|heard)\b", re.I)
_NEGATED_REFUSAL = re.compile(
    r"(?:(?:n['’]t|\bnot|\bnever)\s+(?:(?:ever|to)\s+)*"
    r"(?:(?:tell|told|say|said|saying|ask(?:ed|ing)?|want(?:ed)?|mean|meant)\s+"
    r"(?:(?:you|me)\s+)?(?:to\s+)?|(?:have|need)\s+to\s+)?|\b(?:did|does)\s+)\Z", re.I)
_REJECT_MODEL = re.compile(r"\s+(?:is\s+not|isn['’]?t)\s+what\s+(?:i|we)\s+want\s*[.!]*", re.I)
_POLITE = r"(?:can|could|would|will)\s+you"
_PREFERENCE = r"(?:(?:i|we)\s+want|i['’]d\s+like)"
_DIRECTIVE = re.compile(_LEAD + "(?:" + _POLITE + r"[\s,]+" + _LEAD + r")?"
                        r"(?:(?:" + _PREFERENCE + r"\s+(?:(?:you\s+)?to\s+)?)?"
                        r"(?:(?P<have_or_let>have|let)|use|try|run|put|give|assign|pick|choose|switch|go\s+with)"
                        r"(?P<filler>(?:\s+(?:the|a|an|only|just|it|this|that|these|to|with|on|claude|gpt|"
                        r"task|job|review|reviewer|worker|developer)){0,4})|"
                        + _PREFERENCE + r"(?:\s+(?:the|a|an|only|just|claude|gpt)){0,4})\s+", re.I)
# "Render some options with Fable": work, a short object, then the model, ending the sentence. The object
# can't be a fault or a fit ("the issues with", "make it work with"), which talk about the model. In
# "review my chat with Fable" the model can say which chat, so "review" takes only a bare code noun.
_WORK_WITH = re.compile(_LEAD + "(?:" + _POLITE + r"[\s,]+" + _LEAD + r")?"
                        r"(?:" + _PREFERENCE + r"\s+(?:you\s+)?to\s+)?"
                        r"(?:review\s+(?:this|these|the|my|our)\s+"
                        r"(?:patch(?:es)?|branch(?:es)?|(?:diff|change|commit|code|pr|pull\s+request|function)s?)|"
                        r"(?:render|draw|sketch|design|prototype|mock(?:\s+up)?|make|create|build|write|draft|"
                        r"generate|do|redo|implement|plan)"
                        r"(?:\s+(?:me|us))?"
                        r"(?:\s+(?!(?:about|of|on|for|in|to|from|and|vs|versus|between|like|not|problems?|issues?|"
                        r"bugs?|errors?|troubles?|differences?|comparisons?|experiences?|failures?|works?|runs?|"
                        r"compatible|wrong)\b)"
                        # nor an exchange had with the model, or a record of one, as the thing worked on
                        # ("review my chat log with"); one that only describes it is fine ("a chat mockup")
                        r"(?!(?:conversation|chat|call|meeting|discussion|talk|session|thread|exchange|"
                        r"interaction|transcript|recording|log|history|summary|summaries|recap|note)s?\s+with\b)"
                        r"[\w-]+){1,3})"
                        r"\s+with\s+(?:(?:claude|gpt)\s+)?", re.I)
_WORK_END = re.compile(r"(?:\s+for\s+(?:me|us|this|that))?(?:,?\s*please)?\s*[.!?]*", re.I)
_MODEL_QUALIFIERS = re.compile(r"\A(?:\s+(?:model|\d+(?:\.\d+)*)(?![\w-]|\.\w))+", re.I)
_POSSESSIVE_SUFFIX = re.compile(r"['’](?:s\b|(?!\w))", re.I)
_ARTIFACT_SUFFIX = re.compile(r"\s+(?:(?:output|answer|review|plan|version|"
                              r"result|draft|note|code|work)s?|summar(?:y|ies))\b", re.I)
_UNSURE = re.compile(r"\b(?:if|unless|maybe|perhaps|wonder|or|whether|why|which|said|told|"
                     r"suggested|quoted|heard)\b", re.I)
_QUESTION = re.compile(r"^(?!" + _LEAD + _POLITE + r"\b)"
                       r"(?:.*[?？]$|" + _LEAD + r"have\s+(?:we|you|i|they|it)\b)", re.I)
_DEFAULTS = re.compile(_LEAD + r"(?:(?:use|go\s+back\s+to)\s+(?:the\s+)?(?:defaults|default\s+models?)|"
                       r"let\s+brindle\s+(?:choose|pick|decide)(?:\s+(?:the\s+)?models?)?)"
                       r"(?:\s+(?:again|from\s+now\s+on))?(?:,?\s+please)?\s*[.!]*", re.I)
_SEPARATOR = r"[\s\-\u2010\u2011]+"
_VERSION = r"\d+(?:\.\d+)*"
_QUOTE_ENDS = dict(zip("`'\"“«「『„‘", "`'\"”»」』“’"))


class ModelChoiceError(ValueError):
    pass


def _model_key(name: str) -> str:
    return re.sub(_SEPARATOR, " ", name).casefold()


@lru_cache(maxsize=1)
def _model_labels() -> dict[str, set[str]]:
    labels: dict[str, set[str]] = {}
    for profile in profiles.builtin_names():
        if not profile.startswith(("dev.", "review.")):
            continue
        family = profile.split(".")[1]
        names = {profile, family}
        if family.startswith(("claude-", "gpt-")):
            names.add(family.split("-", 1)[1])
        raw = profiles._builtin_text("brindle.builtin_agents", profile)
        if raw:
            model = profiles._frontmatter(raw)[0].get("model")
            if model:
                names.add(model)
        for name in names:
            labels.setdefault(_model_key(name), set()).add(profile)
    for old, current in model_names.ALIASES.items():
        labels.setdefault(_model_key(old), set()).add(current)
    return labels


def input_terms() -> list[str]:
    """Terms the terminal can recognize before sending potential consent for verification."""
    names = _model_labels().keys()
    return sorted(names | {name.replace(" ", "-") for name in names} | {"default", "defaults", "let brindle"})


@lru_cache(maxsize=1)
def _model_mention() -> re.Pattern:
    """A model's name with hyphens or spaces, and any version before, inside or after it."""
    between = _SEPARATOR + "(?:" + _VERSION + _SEPARATOR + ")?"
    names = [(_SEPARATOR if re.search(r"\d", name) else between).join(map(re.escape, name.split(" ")))
             for name in sorted(_model_labels(), key=len, reverse=True)]
    return re.compile(r"(?<![\w.-])(?:\d+\.\d+" + _SEPARATOR + ")?(" + "|".join(names)
                      + r")(?:-\d+(?:[.-]\d+)*)?(?![\w-]|\.\w)", re.I)


def _mentioned(mention: re.Match[str]) -> set[str]:
    name = _model_key(mention[1])
    return _model_labels().get(name) or _model_labels().get(re.sub(" " + _VERSION + "(?= )", "", name), set())


def _mask_quote(match: re.Match[str]) -> str:
    span = match[0]
    if span[-1] == _QUOTE_ENDS.get(span[0], span[0]) and _model_mention().fullmatch(span[1:-1]):
        return span       # a quoted model is a name, not a quoted directive
    return "\0" * len(span)


def _model_context(sentence: str, mention: re.Match[str]) -> tuple[str, str]:
    prefix, suffix = sentence[:mention.start()], sentence[mention.end():]
    if closing_quote := _QUOTE_ENDS.get(prefix[-1:]):
        prefix = prefix[:-1]
        suffix = suffix.removeprefix(closing_quote)
    return prefix, _MODEL_QUALIFIERS.sub("", suffix)


def _picks_model(sentence: str, mention: re.Match[str]) -> bool:
    prefix, suffix = _model_context(sentence, mention)
    directive = _DIRECTIVE.fullmatch(prefix)
    if _WORK_WITH.fullmatch(prefix) and _WORK_END.fullmatch(suffix):
        return True
    if not directive or _POSSESSIVE_SUFFIX.match(suffix):
        return False
    return not _ARTIFACT_SUFFIX.match(suffix) or bool(directive["have_or_let"] and not directive["filler"])


def _bare_refusal_end(suffix: str) -> bool:
    """A bare refusal can end with a list of models followed by a refusal ending."""
    while link := _MODEL_LIST_LINK.match(suffix):
        model = suffix[link.end():]
        closing_quote = _QUOTE_ENDS.get(model[:1])
        mention = _model_mention().match(model[1:] if closing_quote else model)
        if not mention:
            return False
        suffix = model[mention.end() + bool(closing_quote):]
        if closing_quote:
            if not suffix.startswith(closing_quote):
                return False
            suffix = suffix[1:]
        suffix = _MODEL_QUALIFIERS.sub("", suffix)
    return bool(_REFUSAL_END.fullmatch(suffix))


def _withdraws_model(sentence: str, mention: re.Match[str], *, after_refusal: str | None) -> bool:
    prefix, suffix = _model_context(sentence, mention)
    if _POSSESSIVE_SUFFIX.match(suffix) or _ARTIFACT_SUFFIX.match(suffix):
        return False
    if after_refusal is not None and _MODEL_LIST_LINK.fullmatch(prefix.removeprefix(after_refusal)):
        return True
    if refusal := _STOP_USING.search(prefix):
        return not _NEGATED_REFUSAL.search(prefix[:refusal.start()])
    if not prefix and _REJECT_MODEL.fullmatch(suffix):
        return True
    if _BARE_REFUSAL.fullmatch(prefix):
        return _bare_refusal_end(suffix)
    contrast = _NOT_THIS_MODEL.search(prefix)
    return bool(contrast and (_DIRECTIVE.match(prefix[:contrast.start()])
                              or _WORK_WITH.fullmatch(prefix[:contrast.start()] + " with ")))


def _instructions(text: str) -> dict[str, bool]:
    """Map profiles to the last grant or withdrawal in verified input."""
    choices: dict[str, bool] = {}
    for part in _SENTENCE.split(visual_offers._QUOTED.sub(_mask_quote, text)):
        sentence = part.strip(" \t\r\0")
        mentions = list(_model_mention().finditer(sentence))
        named = {profile for mention in mentions for profile in _mentioned(mention)}
        if not named:
            if _DEFAULTS.fullmatch(sentence):
                choices = {profile: False for models in _model_labels().values() for profile in models}
        elif _WITHDRAW.search(sentence):
            if not _WITHDRAW_UNSURE.search(sentence) and not _QUESTION.match(sentence):
                after_refusal = None
                for mention in mentions:
                    if _withdraws_model(sentence, mention, after_refusal=after_refusal):
                        choices.update(dict.fromkeys(_mentioned(mention), False))
                        end = mention.end()
                        if sentence[end:end + 1] == _QUOTE_ENDS.get(sentence[mention.start() - 1:mention.start()]):
                            end += 1
                        after_refusal = sentence[:end]
                    else:
                        after_refusal = None
        elif (len({profile.split(".")[1] for profile in named}) == 1
              and _picks_model(sentence, mentions[0])
              and not _UNSURE.search(sentence) and not _QUESTION.match(sentence)):
            choices.update(dict.fromkeys(named, True))
    return choices


@dataclass(frozen=True)
class _GrantOwner:
    key: str
    identity: str | None
    generation: str


def _current_owner(*, reuse_verified: bool = False) -> _GrantOwner | None:
    """Resolve the company owner, or the empty owner for signed-out local use."""
    from brindle import company_identity, company_login, provider_homes, providers, signin_pause
    from brindle.pro import auth

    generation = auth.signin_generation_or_none()
    if generation is None:
        return None
    try:
        ident = (signin_pause.verified_claude_identity()
                 if reuse_verified and "claude" not in provider_homes._agent_home.get() else None)
        local = False
        account = None
        if not ident:
            got = signin_pause.check("claude", cache=False)
            if got is not None and got[0].kind == "ok" and got[0].ident != "claude org none":
                ident = got[0].ident
            elif got is not None and not got[1] and (got[0].kind == "signed_out" or got[0].ident == "claude org none"):
                local = not signin_pause._brindle_signed_in()
            elif got is None or (got[0].kind == "undetermined" and not company_login.which(providers.claude_binary())):
                if company_identity._setup() is None:
                    if signin_pause._brindle_signed_in():
                        account = _brindle_account()   # no Claude CLI to verify: the brindle user stands in
                    else:
                        local = True
    except Exception:  # A failed identity lookup must leave the typed message deliverable.
        return None
    if auth.signin_generation_or_none() != generation:
        return None
    if ident:
        company = company_identity._company_of(ident)
        key = ":".join(company) if company else f"identity:{ident.casefold()}"
        return _GrantOwner(key, ident, generation)
    if account:
        return _GrantOwner(f"brindle:{account}", None, generation)
    return _GrantOwner("", None, generation) if local else None


def _brindle_account() -> str | None:
    """The signed-in brindle user's id: each user's grants are their own, across orgs."""
    from brindle.pro import license

    try:
        return license.current(refresh=False).sub or None
    except Exception:  # noqa: BLE001 - no usable entitlement: no account to own a grant
        return None


@dataclass(frozen=True)
class PersonWords:
    choices: dict[str, bool]
    owner: _GrantOwner
    at: float


def prepare_person_words(text: str, at: float) -> PersonWords | None:
    """Resolve any typed model instructions before taking a database write lock."""
    if len(text) > visual_offers.MAX_KEPT_CHARS or visuals.secret_finding(text, "the message"):
        return None
    choices = _instructions(text)
    if not choices:
        return None
    if (owner := _current_owner()) is not None:
        return PersonWords(choices, owner, at)
    # A withdrawal needs no verified owner: it ends the grant under every owner who has one.
    withdrawn = {profile: False for profile, granted in choices.items() if not granted}
    return PersonWords(withdrawn, None, at) if withdrawn else None


def _owner_still_current(root_id: str, owner: _GrantOwner) -> bool:
    from brindle import company_identity, signin_pause
    from brindle.pro import auth

    with signin_pause.reading(fresh=True):
        recorded = signin_pause.recorded_identity(root_id)
    if recorded and not company_identity.matches(recorded, owner.identity):
        return False
    return auth.signin_generation_or_none() == owner.generation


def note_person_words(c, root_id: str, words: PersonWords | None) -> None:
    """Store prepared instructions with the same transaction as their input."""
    if words is None:
        return
    owner, at = words.owner, words.at
    # A withdrawal ends the grant under every owner, whether or not the owner could be verified.
    c.executemany("UPDATE repo_model_grants SET granted=0, said_at=? WHERE profile=? AND "
                  "path_key(repo_root) IN (SELECT path_key(w.repo_root) FROM agents a "
                  "JOIN workspaces w ON w.id=a.workspace_id WHERE a.id=? "
                  "UNION ALL SELECT path_key(repo_root) FROM session_repos WHERE root_id=? AND added_at<=?) "
                  "AND said_at<=?",
                  [(at, profile, root_id, root_id, at, at)
                   for profile, granted in words.choices.items() if not granted])
    if owner is None or not _owner_still_current(root_id, owner):
        return
    c.executemany("INSERT INTO repo_model_grants (repo_root, profile, owner, granted, said_at) "
                  "SELECT path_key(repo_root), ?, ?, ?, ? FROM ("
                  "SELECT w.repo_root FROM agents a JOIN workspaces w ON w.id=a.workspace_id WHERE a.id=? "
                  "UNION ALL SELECT repo_root FROM session_repos WHERE root_id=? AND added_at<=?"
                  ") WHERE 1 ON CONFLICT(repo_root, profile, owner) DO UPDATE SET "
                  "granted=excluded.granted, said_at=excluded.said_at "
                  "WHERE excluded.said_at>said_at OR (excluded.said_at=said_at AND excluded.granted=0)",
                  [(profile, owner.key, granted, at, root_id, root_id, at)
                   for profile, granted in words.choices.items()])


def named_model(profile: str | None, repo_root: str | None) -> str | None:
    name = (profile or "").strip()
    canonical = model_names.canonical(name)
    if (canonical.startswith(("dev.", "review.")) and canonical in profiles.builtin_names()
            and profiles.current_name(name, repo_root) == canonical):
        return canonical
    return None


def standing(db: DB | None, repo_root: str | None, profile: str) -> bool:
    """Read the repo's current typed authorization, including on an existing session."""
    if db is None or repo_root is None:
        return False
    where = f"{paths.sql_same('repo_root')} AND profile=?"
    args = (paths.sql_arg(repo_root), profile)
    if not db.conn.execute(f"SELECT 1 FROM repo_model_grants WHERE {where} LIMIT 1", args).fetchone():
        return False
    owner = _current_owner(reuse_verified=True)
    if owner is None:
        return False
    row = db.conn.execute(
        f"SELECT granted FROM repo_model_grants WHERE {where} AND owner=? "
        "ORDER BY said_at DESC, granted ASC LIMIT 1", (*args, owner.key)).fetchone()
    return bool(row and row["granted"])


def standing_fable(db: DB | None, repo_root: str | None, tier: str | None) -> bool:
    return tier in ("heavy", "advanced") and standing(db, repo_root, "dev.claude-fable")


def _excluded(cfg: config.RepoConfig, repo_root: str, profile: str) -> bool:
    return bool(cfg.exclude_providers and profiles.load_profile(profile, repo_root).provider in cfg.exclude_providers)


_CLAUDE_HELPER_FAMILY = re.compile(r"claude-(?:\d+(?:-\d+)*-)?(fable|opus|sonnet|haiku)(?:-\d+(?:-\d+)*)?")
_CLAUDE_HELPER_ALIASES = ("fable", "opus", "sonnet", "haiku")


def claude_helper_model(payload: dict) -> str | None:
    """The explicit override, if Claude Code's Agent call supplied one."""
    tool_input = payload.get("tool_input")
    model = tool_input.get("model") if isinstance(tool_input, dict) else None
    if not isinstance(model, str) or model.strip().lower() in ("", "inherit"):
        return None   # Claude Code uses the agent type's model or inherits the session's
    return model.strip().lower()


def claude_helper_denial(db: DB, caller_id: str, payload: dict) -> str | None:
    """Agent has no field for quoting the person, so read their current grant directly."""
    model = claude_helper_model(payload)
    if model is None:
        return None

    from brindle import agents, model_catalog, policy, supervisor_state

    model_id = model.removesuffix("[1m]")
    override = (os.environ.get(f"ANTHROPIC_DEFAULT_{model_id.upper()}_MODEL")
                if model_id in _CLAUDE_HELPER_ALIASES else None)
    path, session = payload.get("transcript_path"), payload.get("session_id")
    if isinstance(path, str) and path and isinstance(session, str) and session:
        current = supervisor_state.claude_tool_model(Path(path), session, payload.get("tool_use_id"))
        if current:
            current = current.strip().lower()
            if model_id in _CLAUDE_HELPER_ALIASES:
                if override:
                    same_model = model_catalog.builtin_normalize(override) == model_catalog.builtin_normalize(current)
                else:
                    current_family = _CLAUDE_HELPER_FAMILY.fullmatch(model_catalog.builtin_normalize(current))
                    same_model = current_family is not None and model_id == current_family[1]
            else:
                same_model = model_id == current.removesuffix("[1m]")
            if same_model:
                return None

    resolved = model_catalog.builtin_normalize(override or model_id)
    match = _CLAUDE_HELPER_FAMILY.fullmatch(resolved)
    family = match[1] if match else None
    repo_root = repos.own_root(db, caller_id)
    profile = f"dev.claude-{family}"
    if family and repo_root and standing(db, repo_root, profile):
        cfg = config.load_repo_config(repo_root)
        if "claude" in cfg.exclude_providers:
            return "Claude is excluded in this repo."
        actual = override or model_id
        try:
            agents._check_launch_model(repo_root, "claude", actual, profiles.load_profile(profile, repo_root))
        except agents.AgentError as exc:
            return str(exc)
        decision = policy.assign_decision(
            cfg, repo_root, profile, str(payload["tool_input"].get("prompt") or ""), "assign",
            actor=db.get_agent(caller_id), running_workers=policy.running_workers(db, repo_root),
            resolved=("claude", actual))
        return None if decision.allowed else decision.reason or "The repo's policy refused the helper."
    how = f" The person can type “Use {family.title()}” in the Brindle app chat for this repo." if family else ""
    return f"Only the person may choose a helper model. Please leave model out.{how}"


def check(db: DB, caller_id: str | None, repo_root: str | None, profile: str | None,
          asked: str | None = None, *, guidance: str = "leave agent_profile out and pass weight",
          from_agent: bool = False) -> bool:
    """Enforce standing authorization for explicit agent model choices. Older callers may still pass asked."""
    model = named_model(profile, repo_root) if caller_id or from_agent else None
    if model is None:
        return False
    if repo_root and standing(db, repo_root, model):
        if _excluded(config.load_repo_config(repo_root), repo_root, model):
            raise ModelChoiceError(f"{model} is excluded in this repo.")
        return True
    family = model.split(".")[1].removeprefix("claude-").removeprefix("gpt-").replace("-", " ").title()
    how = f"The person can type “Use {family}” in the Brindle app chat for this repo."
    raise ModelChoiceError(f"Only the person may choose a built-in model. Please {guidance}. {how}")


def prepare_milestones(db: DB, root_id: str, items: list[tuple], previous: list[Milestone],
                       asked: str | None) -> tuple[list[tuple], list[tuple]]:
    repo_root = repos.own_root(db, root_id)
    stored = {milestone.title: milestone.profile for milestone in previous}
    merged, changed = [], []
    for title, check_cmd, detail, profile, alias, *phase in items:
        prior = stored.get(title)
        selected = profile or prior
        item = (title, check_cmd, detail, selected, alias, *phase)
        if selected != prior:
            attached = repos.resolve_attached(db, root_id, alias) if alias else None
            check(db, root_id, attached.repo_root if attached else repo_root, selected, asked,
                  guidance="omit the milestone profile and pass weight when assigning")
            changed.append(item)
        merged.append(item)
    return merged, changed


def record_milestones(c, root_id: str, sent: list[tuple], *, from_agent: bool) -> None:
    """Keep provenance for an explicit agent-written milestone profile."""
    c.execute("DELETE FROM agent_milestone_profiles WHERE root_id=? AND NOT EXISTS "
              "(SELECT 1 FROM milestones m WHERE m.root_id=? AND m.title=agent_milestone_profiles.title "
              "AND m.profile=agent_milestone_profiles.profile)", (root_id, root_id))
    if from_agent:
        c.executemany("INSERT OR IGNORE INTO agent_milestone_profiles VALUES (?,?,?)",
                      [(root_id, m[0], m[3]) for m in sent if len(m) > 3 and m[3]])


def milestone_profile(db: DB, root_id: str, milestone: Milestone, repo_root: str) -> tuple[str | None, bool]:
    profile = (milestone.profile or "").strip()
    model = named_model(profile, repo_root)
    if model and db.conn.execute(
            "SELECT 1 FROM agent_milestone_profiles WHERE root_id=? AND title=? AND profile=?",
            (root_id, milestone.title, milestone.profile)).fetchone():
        if standing(db, repo_root, model) and not _excluded(config.load_repo_config(repo_root), repo_root, model):
            return profile, True
        return None, False
    return profile or None, False
