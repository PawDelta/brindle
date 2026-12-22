"""Person authorization for explicit built-in model choices at agent entry points."""
from __future__ import annotations

import re
from functools import lru_cache

from brindle import autopilot, model_names, profiles, visual_offers, visuals
from brindle.db import DB, Milestone

REQUESTED = "Requested by the person"

_LEAD = r"(?:(?:please|okay|ok|yes|now|just|actually|let['’]?s|i want (?:you )?to)[ ,]+)*"
_DIRECTIVE = re.compile(r"\b(?:use|try|run|have|let|put|give|assign|pick|choose|select|want|(?:switch to)|(?:go with))\b", re.I)
_TASK_WITH = re.compile(r"\b(?:ask|build|check|code|debug|delegate|do|fix|handle|implement|review|solve|test|work|write)\b"
                        r".*\bwith\s+[`\"]?$", re.I)
_BARE_NEGATION = re.compile(_LEAD + r"(?:not|no|avoid|skip|rather than|instead of|stop (?:using|running))\s+", re.I)
_DEFAULTS = re.compile(_LEAD + r"(?:let (?:brindle|routing) (?:pick|choose|decide)|"
                       r"(?:use|go back to|switch back to) (?:brindle['’]s |the )?(?:defaults?|routing)"
                       r"(?: model| models| settings)?)(?:\s+(?:please|from now on))?\s*[.!…]*", re.I)
_SENTENCE = re.compile(r"(?<=[.!?…？])\s+|\n+")
_CLAUSE = re.compile(r"[,;]\s*|\s+but\s+|\s+(?=\b(?:rather than|instead of)\b)", re.I)
_POLITE_QUESTION = re.compile(_LEAD + r"(?:can|could|would|will) you\b", re.I)
_QUESTION = re.compile(_LEAD + r"(?:why|what|which|who|when|where|how|should (?:we|i|you)|"
                       r"(?:can|could|would|will) (?:we|i)|is|are|do(?! not\b)|does|did)\b", re.I)
_UNCLEAR = re.compile(r"\b(?:if|unless|maybe|perhaps|wonder|whether|said|suggested|quoted|or)\b", re.I)
_MENTION_ONLY = re.compile(r"\b(?:about|of)\s*$|\b(?:what|why|how|who|which|when|where)\b", re.I)
_STATEMENT = re.compile(_LEAD + r"(?:i|we|you|they)\s+(?:use|run|have|try)\b", re.I)


class ModelChoiceError(ValueError):
    pass


@lru_cache(maxsize=1)
def _model_labels() -> dict[str, set[str]]:
    labels: dict[str, set[str]] = {}
    for profile in profiles.builtin_names():
        if not profile.startswith(("dev.", "review.")):
            continue
        family = profile.split(".")[1]
        names = {profile, family, family.replace("-", " ")}
        if family.startswith(("claude-", "gpt-")):
            names.add(family.split("-", 1)[1])
        raw = profiles._builtin_text("brindle.builtin_agents", profile)
        if raw:
            model = profiles._frontmatter(raw)[0].get("model")
            if model:
                names.update((model, model.replace("-", " ")))
        for name in names:
            labels.setdefault(name.casefold(), set()).add(profile)
    for old, current in model_names.ALIASES.items():
        labels.setdefault(old, set()).add(current)
    return labels


def input_terms() -> list[str]:
    """Terms the terminal can recognize before sending potential consent for verification."""
    return sorted(_model_labels().keys() | {"default", "defaults", "routing", "let brindle"})


@lru_cache(maxsize=1)
def _model_mention() -> re.Pattern:
    names = sorted(_model_labels(), key=len, reverse=True)
    return re.compile(r"(?<![\w.-])(?P<quote>[`\"]?)(?P<model>" + "|".join(map(re.escape, names)) +
                      r")(?P=quote)(?![\w-]|\.\w)", re.I)


def _clauses(text: str):
    """Yield clauses outside mentions with their original spelling."""
    unquoted = visual_offers._QUOTED.sub(
        lambda m: m[0] if _model_mention().fullmatch(m[0]) else "\0" * len(m[0]), text)
    start = 0
    for sentence in _SENTENCE.split(unquoted):
        start = unquoted.index(sentence, start)
        original = text[start:start + len(sentence)]
        start += len(sentence)
        phrase = sentence.strip()
        polite = _POLITE_QUESTION.match(phrase)
        if (visual_offers._CONDITIONAL.match(phrase) or (not polite and
                (_QUESTION.match(phrase) or phrase.endswith(("?", "？"))))):
            continue
        begin = 0
        for part in _CLAUSE.split(sentence):
            begin = sentence.index(part, begin)
            end = begin + len(part)
            prior = sentence[:begin].rstrip(" ,;") + " "
            if not visual_offers._NEGATED.search(prior.casefold()):
                yield part.strip(), original[begin:end].strip()
            begin = end


def _instructions(text: str) -> dict[str, list[str]]:
    """Each mentioned model gets its own directive. An empty list withdraws it."""
    choices: dict[str, list[str]] = {}
    for clause, original in _clauses(text):
        if _DEFAULTS.fullmatch(clause):
            choices = {profile: [] for models in _model_labels().values() for profile in models}
            continue
        mentions = list(_model_mention().finditer(clause))
        if len(mentions) != 1 or _UNCLEAR.search(clause):
            continue
        model = mentions[0]
        before = clause[:model.start()]
        bare_negation = _BARE_NEGATION.match(before)
        directive = (not _MENTION_ONLY.search(before) and not _STATEMENT.match(before)
                     and (_DIRECTIVE.search(before) or _TASK_WITH.search(before)))
        if not (directive or bare_negation):
            continue
        negative = bare_negation or visual_offers._NEGATES.search(clause.casefold())
        for profile in _model_labels()[model["model"].casefold()]:
            if negative:
                choices[profile] = []
            else:
                choices.setdefault(profile, []).append(original)
    return choices


def note_person_words(c, root_id: str, text: str, at: float) -> None:
    """Store per-model instructions from verified typed input, in input order."""
    if len(text) > visual_offers.MAX_KEPT_CHARS or visuals.secret_finding(text, "the message"):
        return
    cancelled = visual_offers._cancels(text)
    c.executemany("INSERT INTO person_model_grants (root_id, profile, words, said_at) VALUES (?,?,?,?) "
                  "ON CONFLICT(root_id, profile) DO UPDATE SET words=excluded.words, said_at=excluded.said_at "
                  "WHERE excluded.said_at>said_at",
                  [(root_id, profile, text if clauses else "", at)
                   for profile, clauses in _instructions(text).items() if not (cancelled and clauses)])


def named_model(profile: str | None, repo_root: str | None) -> str | None:
    name = (profile or "").strip()
    canonical = model_names.canonical(name)
    if (canonical.startswith(("dev.", "review.")) and canonical in profiles.builtin_names()
            and profiles.current_name(name, repo_root) == canonical):
        return canonical
    return None


def _current_words(db: DB, root_id: str, profile: str) -> str:
    row = db.conn.execute("SELECT words FROM person_model_grants WHERE root_id=? AND profile=?",
                          (root_id, profile)).fetchone()
    return row["words"] if row else ""


def check(db: DB, caller_id: str | None, repo_root: str | None, profile: str | None,
          asked: str | None, *, guidance: str = "leave agent_profile out and pass weight",
          from_agent: bool = False) -> bool:
    """Enforce the choice only for an explicit model supplied by an agent."""
    model = named_model(profile, repo_root) if caller_id or from_agent else None
    if model is None:
        return False
    words = _current_words(db, autopilot.root_of(db, caller_id), model) if caller_id else ""
    if words and asked and len(asked) <= visual_offers.MAX_KEPT_CHARS:
        quote = asked.strip()
        clauses = _instructions(words).get(model, ())
        if (clauses and quote and _instructions(quote).get(model) and visual_offers.word_quote(quote).search(words)
                and any(quote in clause or clause in quote for clause in clauses)):
            return True
    how = ("Pass the person's exact request from the app chat as asked." if words
           else f"The person can type “Use {model}” in the Brindle app chat for this session.")
    raise ModelChoiceError(f"Only the person may choose a built-in model. Please {guidance}. {how}")


def prepare_milestones(db: DB, root_id: str, items: list[tuple], previous: list[Milestone],
                       asked: str | None) -> tuple[list[tuple], list[tuple]]:
    from brindle import repos

    repo_root = repos.own_root(db, root_id)
    stored = {milestone.title: milestone.profile for milestone in previous}
    merged, changed = [], []
    for title, check_cmd, detail, profile, alias, *phase in items:
        prior = stored.get(title)
        selected = prior if profile is None else profile or None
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
        return (profile, True) if _current_words(db, root_id, model) else (None, False)
    return profile or None, False
