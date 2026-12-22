"""Person authorization for explicit built-in model choices at agent entry points."""
from __future__ import annotations

import re
from functools import lru_cache

from brindle import autopilot, model_names, profiles, visual_offers, visuals
from brindle.db import DB, Milestone

REQUESTED = "Requested by the person"

_LEAD = (r"(?:(?:please|okay|ok|yes|now|just|actually|then|also|and|but|so|let['’]?s|go ahead and|from now on|"
         r"for (?:this|the) (?:task|review|job|fix|bug))\s+)*")
_POLITE = r"(?:can|could|would|will) you"
_REQUEST_LEAD = _LEAD + r"(?:(?:" + _POLITE + "|" + visual_offers._ASK_YOU_TO + r")\s+" + _LEAD + r")?"
_DIRECTIVE_VERB = r"(?:use|try|run|have|let|put|give|assign|pick|choose|select|switch to|go with)"
_TASK_VERB = r"(?:ask|build|check|code|debug|delegate|do|fix|handle|implement|review|solve|test|work|write)"
_DIRECTIVE = re.compile(_REQUEST_LEAD + _DIRECTIVE_VERB + r"\b", re.I)
_TASK_WITH = re.compile(_REQUEST_LEAD + _TASK_VERB + r"\b.*\bwith\s*$", re.I)
_REQUEST_START = re.compile(_REQUEST_LEAD + "(?:" + _DIRECTIVE_VERB + "|" + _TASK_VERB + r")\b", re.I)
_WANT = re.compile(_LEAD + r"(?:i|we) (?:want|would prefer)\s+(?:the\s+)?$", re.I)
_NEGATION = r"(?:do not|should not|don['’]?t|shouldn['’]?t|never|no longer|under no circumstances)"
_DANGLING = re.compile(_LEAD + r"(?:(?:i|we|you)\s+)?" + _NEGATION +
                       r"(?:\s+(?:ever|even|really|actually|under any circumstances))*", re.I)
_WITHDRAW_WORDS = (r"(?:" + _NEGATION + r"|(?:can|won|wouldn|couldn|mustn|needn)['’]?t|cannot|"
                   r"(?:must|will|would|could|need) not|avoid|skip|rather than|instead of|"
                   r"(?:stop|quit) (?:using|running|assigning|choosing|picking))")
_WITHDRAW = re.compile(r"\b" + _WITHDRAW_WORDS + r"\b", re.I)
_WITHDRAW_START = re.compile(_REQUEST_LEAD + r"(?:(?:i|we|you)\s+(?:need to\s+|should\s+|must\s+)?)?" +
                             _WITHDRAW_WORDS + r"\b", re.I)
_BARE_WITHDRAW = re.compile(r"\b(?:not|no(?:\s+more)?|without)\s+(?:the\s+)?$", re.I)
_DEFAULTS = re.compile(_REQUEST_LEAD + r"(?:let (?:brindle|routing) (?:pick|choose|decide)(?: (?:the )?models?)?|"
                       r"(?:use|go back to|switch back to) (?:brindle['’]s |the )?"
                       r"(?:defaults|default (?:model|models|settings)|routing))"
                       r"(?:\s+(?:please|now|from now on|instead|again|thanks|"
                       r"for (?:the rest of )?(?:this|the) (?:session|task)|"
                       r"for (?:everything|(?:all|every)(?: (?:tasks?|reviews?|workers?|models?))?)))*\s*[.!…]*", re.I)
_SENTENCE = re.compile(r"(?<=[.!?…？])\s+|\n+")
_CLAUSE = re.compile(r"(?P<coordinating>(?:[,;]\s*|\s+)(?:and(?: then)?|then)\s+)(?=" + _REQUEST_LEAD +
                     "(?:" + _DIRECTIVE_VERB + "|" + _TASK_VERB + "|" + _WITHDRAW_WORDS + r"|not|no)\b)"
                     r"|[,;]\s*|\s+but\s+|\s+(?=\b(?:rather than|instead of)\b)", re.I)
_POLITE_QUESTION = re.compile(r"(?:no,\s*)?" + _LEAD + _POLITE + r"\b", re.I)
_QUESTION = re.compile(_LEAD + r"(?:why|what|which|who|when|where|how|should (?:we|i|you)|"
                       r"(?:can|could|would|will) (?:we|i)|(?:do|have) (?:we|you|i|they)|is|are|does|did)\b", re.I)
_UNCLEAR = re.compile(r"\b(?:if|unless|maybe|perhaps|wonder|whether|or|said|told|suggested|quoted)\b", re.I)
_UNCLEAR_JOIN = re.compile(_UNCLEAR.pattern + r"|\bwhy\b", re.I)
_MENTION_ONLY = re.compile(r"\b(?:about|of)\s*$|\b(?:what|why|how|who|which|when|where)\b", re.I)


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


def _withdraws(text: str) -> bool:
    return bool(_WITHDRAW.search(text) or _BARE_WITHDRAW.search(text))


def _can_join_request(preceding: str) -> bool:
    if _withdraws(preceding):
        return bool(_WITHDRAW_START.match(preceding) and _model_mention().search(preceding))
    return bool(_REQUEST_START.match(preceding))


def _clause_spans(sentence: str):
    """Split joined grants only when the preceding clause establishes a directive."""
    start = 0
    for split in _CLAUSE.finditer(sentence):
        if split["coordinating"] and not _WITHDRAW_START.match(sentence, split.end()):
            if (_UNCLEAR_JOIN.search(sentence, 0, split.start())
                    or not _can_join_request(sentence[start:split.start()].strip())):
                continue
        yield start, split.start()
        start = split.end()
    yield start, len(sentence)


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
        if not polite and (_QUESTION.match(phrase) or phrase.endswith(("?", "？"))):
            continue
        can_grant = not visual_offers._CONDITIONAL.match(phrase)
        dangling = False
        for begin, end in _clause_spans(sentence):
            clause = sentence[begin:end].strip()
            if _DANGLING.fullmatch(clause):
                dangling = True
            else:
                yield clause, original[begin:end].strip(), dangling, can_grant
                if _DIRECTIVE.match(clause) or _WITHDRAW.match(clause):
                    dangling = False


def _instructions(text: str) -> dict[str, list[str]]:
    """Each mentioned model gets its own directive. An empty list withdraws it."""
    choices: dict[str, list[str]] = {}
    for clause, original, dangling, can_grant in _clauses(text):
        if not dangling and _DEFAULTS.fullmatch(clause):
            choices = {profile: [] for models in _model_labels().values() for profile in models}
            continue
        mentions = list(_model_mention().finditer(clause))
        if not mentions:
            continue
        before = clause[:mentions[0].start()]
        directive = _DIRECTIVE.match(before) or _TASK_WITH.match(before) or _WANT.match(before)
        if _withdraws(before) or (dangling and directive):
            for match in mentions:
                for profile in _model_labels()[match["model"].casefold()]:
                    choices[profile] = []
            continue
        if dangling or not can_grant or len(mentions) != 1 or _UNCLEAR.search(clause):
            continue
        model = mentions[0]
        if (directive and not _MENTION_ONLY.search(before)
                and not visual_offers._NEGATES.search(clause[model.end():].casefold())):
            for profile in _model_labels()[model["model"].casefold()]:
                choices.setdefault(profile, []).append(original)
    return choices


def note_person_words(c, root_id: str, text: str, at: float) -> None:
    """Store per-model instructions from verified typed input, in input order."""
    if len(text) > visual_offers.MAX_KEPT_CHARS or visuals.secret_finding(text, "the message"):
        return
    c.executemany("INSERT INTO person_model_grants (root_id, profile, words, said_at) VALUES (?,?,?,?) "
                  "ON CONFLICT(root_id, profile) DO UPDATE SET words=excluded.words, said_at=excluded.said_at "
                  "WHERE excluded.said_at>said_at",
                  [(root_id, profile, text if clauses else "", at)
                   for profile, clauses in _instructions(text).items()])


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
    family = model.split(".")[1].removeprefix("claude-").removeprefix("gpt-").replace("-", " ").title()
    how = ("Pass the person's exact request from the app chat as asked." if words
           else f"The person can type “Use {family}” in the Brindle app chat for this session.")
    raise ModelChoiceError(f"Only the person may choose a built-in model. Please {guidance}. {how}")


def prepare_milestones(db: DB, root_id: str, items: list[tuple], previous: list[Milestone],
                       asked: str | None) -> tuple[list[tuple], list[tuple]]:
    from brindle import repos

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
        return (profile, True) if _current_words(db, root_id, model) else (None, False)
    return profile or None, False
