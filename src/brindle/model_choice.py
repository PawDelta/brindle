"""Person authorization for explicit built-in model choices at agent entry points."""
from __future__ import annotations

import re
from functools import lru_cache

from brindle import autopilot, model_names, profiles, visual_offers, visuals
from brindle.db import DB, Milestone

REQUESTED = "Requested by the person"

_USE = (r"(?:use|pick|choose|select|switch to|go with|(?:run|put|do) .+? (?:on|with)|"
        r"i(?:['’]d| would)? (?:want|prefer|like))\s+")
_LEAD = r"(?:(?:please|okay|ok|yes|now|just|actually|let['’]?s|i want (?:you )?to)[ ,]+)*"
_REQUEST = re.compile(_LEAD + r"(?:(?:" + visual_offers._ASK_YOU_TO + r")\s+)?" + _USE, re.I)
_REFUSAL = re.compile(_LEAD + r"(?:(?:i|we)\s+)?(?:don['’]?t|do not|never|stop|avoid|no)\s+"
                      r"(?:(?:more|(?:want|need)(?: (?:you )?to)?|use|using|pick|choose|select)\s+)*", re.I)
_DEFAULTS = re.compile(_LEAD + r"(?:let (?:brindle|routing) (?:pick|choose|decide)|"
                       r"(?:use|go back to|switch back to) (?:brindle['’]s |the )?(?:defaults?|routing)"
                       r"(?: model| models| settings)?)(?:\s*[.!…]*|\s+from now on[.!…]*)", re.I)
_SENTENCE = re.compile(r"(?<=[.!?…])\s+|\n+")
_TAIL = re.compile(r"(?:\s*(?:[.!…]+)?\s*|\s+(?:please|instead|for|on|to|as|from now on)\b.*)", re.I)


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
def _model_at_start() -> re.Pattern:
    names = sorted(_model_labels(), key=len, reverse=True)
    return re.compile(r"(?P<quote>[`\"]?)(?P<model>" + "|".join(map(re.escape, names)) +
                      r")(?P=quote)(?![\w-]|\.\w)", re.I)


def _clauses(text: str):
    """Yield clauses outside mentions with their original spelling."""
    unquoted = visual_offers._QUOTED.sub(
        lambda m: m[0] if _model_at_start().fullmatch(m[0]) else "\0" * len(m[0]), text)
    start = 0
    for sentence in _SENTENCE.split(unquoted):
        start = unquoted.index(sentence, start)
        original = text[start:start + len(sentence)]
        start += len(sentence)
        if sentence.rstrip().endswith(("?", "？")) or visual_offers._CONDITIONAL.match(sentence):
            continue
        yield sentence.strip(), original.strip()


def _requests(text: str) -> dict[str, list[str]]:
    choices: dict[str, list[str]] = {}
    for clause, original in _clauses(text):
        if _changes_choice(clause):
            choices.clear()
            continue
        request = _REQUEST.match(clause)
        if request is None or visual_offers._NEGATES.search(clause.casefold()):
            continue
        model = _model_at_start().match(clause, request.end())
        if model and _TAIL.fullmatch(clause[model.end():]):
            for profile in _model_labels()[model["model"].casefold()]:
                choices.setdefault(profile, []).append(original)
    return choices


def _changes_choice(text: str) -> bool:
    if _DEFAULTS.fullmatch(text):
        return True
    refusal = _REFUSAL.match(text)
    if not refusal:
        return False
    return _model_at_start().match(text, refusal.end()) is not None


def note_person_words(c, root_id: str, text: str, at: float) -> None:
    """Store the latest model instruction from verified typed input."""
    if len(text) > visual_offers.MAX_KEPT_CHARS or visuals.secret_finding(text, "the message"):
        return
    if not _requests(text):
        if not any(_changes_choice(clause) for clause, _ in _clauses(text)):
            return
        text = ""
    c.execute("INSERT INTO person_model_choices (root_id, words, said_at) VALUES (?,?,?) "
              "ON CONFLICT(root_id) DO UPDATE SET words=excluded.words, said_at=excluded.said_at "
              "WHERE excluded.said_at>said_at", (root_id, text, at))


def named_model(profile: str | None, repo_root: str | None) -> str | None:
    name = (profile or "").strip()
    canonical = model_names.canonical(name)
    if (canonical.startswith(("dev.", "review.")) and canonical in profiles.builtin_names()
            and profiles.current_name(name, repo_root) == canonical):
        return canonical
    return None


def _current_words(db: DB, root_id: str) -> str:
    row = db.conn.execute("SELECT words FROM person_model_choices WHERE root_id=?", (root_id,)).fetchone()
    return row["words"] if row else ""


def check(db: DB, caller_id: str | None, repo_root: str | None, profile: str | None,
          asked: str | None, *, guidance: str = "leave agent_profile out and pass weight") -> bool:
    """Enforce the choice only for an explicit model supplied by an agent."""
    model = named_model(profile, repo_root) if caller_id else None
    if model is None:
        return False
    if asked and len(asked) <= visual_offers.MAX_KEPT_CHARS:
        words = _current_words(db, autopilot.root_of(db, caller_id))
        quote = asked.strip()
        clauses = _requests(words).get(model, ())
        if (clauses and quote and model in _requests(quote) and visual_offers.word_quote(quote).search(words)
                and any(quote in clause or clause in quote for clause in clauses)):
            return True
    raise ModelChoiceError(f"Only the person may choose a built-in model. Please {guidance}. "
                           "If they requested it in this session, pass their exact words as asked.")


def check_milestones(db: DB, root_id: str, items: list[tuple], asked: str | None) -> None:
    from brindle import repos

    repo_root = repos.own_root(db, root_id)
    for _, _, _, profile, alias, *_ in items:
        attached = repos.resolve_attached(db, root_id, alias) if alias else None
        check(db, root_id, attached.repo_root if attached else repo_root, profile, asked,
              guidance="omit the milestone profile and pass weight when assigning")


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
        return (profile, True) if model in _requests(_current_words(db, root_id)) else (None, False)
    return profile or None, False
