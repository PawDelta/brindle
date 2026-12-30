"""Person-controlled visual offers and single-use publication grants.

All decisions and grant consumption run in the caller's write transaction.
The user setting permits offers only; it never authorizes publication.
"""
from __future__ import annotations

import hashlib
import json
import logging
import re
import secrets
import sys
import time
import unicodedata

from brindle import bus, config, debuglog, intent, visuals
from brindle.db import DB, PERSON_SENDER, Agent, adopt_visual_grants
from brindle.service.errors import ServiceError

log = logging.getLogger(__name__)
COOLDOWN = 15 * 60
DAY = 24 * 60 * 60
FOLD = 30 * 60
MIN_QUOTE_WORDS = 2     # a lone "yes" or "the" shows nothing about what was asked for
MAX_KEPT_MESSAGES = 8   # per session
MAX_KEPT_CHARS = 32000  # the most the app's input route accepts: a long message can end with an ask
MARK_WINDOW = 15        # how long before its prompt was sent an Enter's report can stand for it
SAID_AT_TICK = 0.001    # a transcript's send times are whole milliseconds, rounded down
LAUNCH_ASK_MARK = "launch-ask"  # the ask for a plan a session was launched with, until its CLI's hook reports it too


def _precise_windows_clock():
    """Windows' precise wall clock, where time.time() is not: Python before 3.13
    reads GetSystemTimeAsFileTime there, which moves in steps of about 15.6 ms
    and lags the true time by up to one step. None elsewhere, or if unavailable."""
    if sys.platform != "win32" or sys.version_info >= (3, 13):
        return None
    try:
        import ctypes

        read = ctypes.WinDLL("kernel32").GetSystemTimePreciseAsFileTime  # type: ignore[attr-defined]
    except (AttributeError, OSError):
        return None

    def now() -> float:
        filetime = ctypes.c_uint64()   # 100 ns steps since 1601, as FILETIME's two little-endian halves
        read(ctypes.byref(filetime))
        return (filetime.value - 116_444_736_000_000_000) / 10_000_000

    return now


_PRECISE = _precise_windows_clock()


def wall_clock() -> float:
    """The time in seconds since the epoch, finer than a millisecond: what a
    direct message's invalidated_at is stamped with, for the app's submitted_at
    (a millisecond Date.now()) to be compared with."""
    return _PRECISE() if _PRECISE is not None else time.time()


def _expire(c, root: str, now: float) -> None:
    c.execute("UPDATE visual_offers SET state='expired', changed_at=? "
              "WHERE root_id=? AND state='open' AND created_at<=?", (now, root, now - FOLD))


def _dto(row) -> dict | None:
    return ({"id": row["id"], "kind": row["kind"], "counts": json.loads(row["counts"]),
             "expires_at": row["created_at"] + FOLD} if row else None)


def current(db: DB, root: str) -> dict | None:
    visuals.require_enabled()
    visuals._unlocked(root)
    with db.tx() as c:
        _expire(c, root, time.time())
        if config.visuals_setting() != "on":
            return None
        return _dto(c.execute("SELECT * FROM visual_offers WHERE root_id=? AND state='open'",
                              (root,)).fetchone())


def offer(db: DB, caller: Agent | None, question: str, kind: str, **counts: int) -> dict:
    visuals.require_enabled()
    root, ws = visuals._session(db, caller)
    if caller.id != root.id:
        return {"offered": False, "reason": "only_supervisors"}
    question = visuals._text(question, "question", visuals.MAX_QUESTION, True)
    visuals._refuse_secrets([("the question", question)])
    keys = ("options", "attributes", "rows", "columns", "steps", "branches", "lines")
    if any(k not in keys or type(v) is not int or not 0 <= v <= 10000 for k, v in counts.items()):
        raise ServiceError("invalid", "counts must be nonnegative integers", 400)
    n = {k: counts.get(k, 0) for k in keys}
    eligible = {
        "options": n["options"] >= 3 or (n["options"] == 2 and n["attributes"] >= 3),
        "comparison": n["rows"] >= 4 and n["columns"] >= 3,
        "flow": n["steps"] >= 5 or n["branches"] >= 1,
        "diff": n["lines"] > 12,
        "layout": True,
    }.get(kind, False)
    normalized = " ".join(re.findall(r"\w+", unicodedata.normalize("NFKC", question).casefold()))
    digest = hashlib.sha256(normalized.encode()).hexdigest()
    now = time.time()
    with db.tx() as c:
        _expire(c, root.id, now)
        history = c.execute("SELECT * FROM visual_offers WHERE root_id=? ORDER BY created_at DESC, rowid DESC",
                            (root.id,)).fetchall()
        reason = None
        if config.visuals_setting() != "on":
            reason = "setting_off"
        elif not eligible:
            reason = "below_threshold"
        elif any(r["state"] == "open" for r in history):
            reason = "open_offer"
        elif any(r["question_hash"] == digest for r in history):
            reason = "duplicate_question"
        elif history and now - history[0]["created_at"] < COOLDOWN:
            reason = "cooldown"
        elif sum(r["created_at"] > now - DAY for r in history) >= 4:
            reason = "daily_cap"
        else:
            decisions = [r for r in history if r["state"] in ("accepted", "dismissed")]
            if len(decisions) >= 2 and all(r["state"] == "dismissed" for r in decisions[:2]) \
                    and now - decisions[0]["changed_at"] < DAY:
                reason = "dismissals"
        if reason:
            return {"offered": False, "reason": reason}
        oid = "o_" + secrets.token_hex(6)
        c.execute("INSERT INTO visual_offers VALUES (?,?,?,?,?,?,?,?,?)",
                  (oid, root.id, digest, question, kind, json.dumps(n), "open", now, now))
    log.debug("visual offer created")
    debuglog.record("visuals", "debug", "offer", {"count": 1})
    bus.publish(db, "visual.offered", repo_root=ws.repo_root, root_id=root.id, offer=oid)
    return {"offered": True, "id": oid}


def resolve(db: DB, root: str, oid: str, accept: bool) -> dict:
    from brindle import agents

    visuals.require_enabled()
    visuals._unlocked(root)
    with db.tx() as c:
        _expire(c, root, time.time())
        row = c.execute("SELECT * FROM visual_offers WHERE id=? AND root_id=? AND state='open'",
                        (oid, root)).fetchone()
        if row is None or config.visuals_setting() != "on":
            raise ServiceError("stale", "this offer is no longer open", 409)
        c.execute("UPDATE visual_offers SET state=?, changed_at=? WHERE id=?",
                  ("accepted" if accept else "dismissed", time.time(), oid))
        maker = db.live_recipient(root)     # a provider switch may have moved the session since the offer
        if accept:
            _grant(c, maker)
            # Queue in the same transaction as the grant: no double delivery on repeated clicks.
            mid = c.execute("INSERT INTO inbox (agent_id, sender_id, body, created_at, held) VALUES (?,?,?,?,0)",
                            (maker, PERSON_SENDER, f"The person asked for a visual of: {row['question']}",
                             time.time())).lastrowid
            c.execute("INSERT INTO inbox_visual_offers (message_id) VALUES (?)", (mid,))
    if accept:
        agents.flush(db, maker)
    log.debug("visual offer %s", "accepted" if accept else "dismissed")
    debuglog.record("visuals", "debug", "accept" if accept else "dismiss", {"count": 1})
    bus.publish_agent(db, "visual.offer_resolved", root, offer=oid)
    return {"accepted": accept}


def _unlink(c, root: str, source: str) -> None:
    """The grant a typed message raised is gone; the message itself isn't spent."""
    c.execute("UPDATE visual_person_words SET source=NULL WHERE root_id=? AND source=?", (root, source))


def _link(c, root: str, text: str, source: str) -> None:
    c.execute("UPDATE visual_person_words SET source=? WHERE id=(SELECT MAX(id) FROM visual_person_words "
              "WHERE root_id=? AND words=? AND source IS NULL)", (source, root, _words(text)))


def _grant(c, root: str, scope: str = "visual") -> None:
    adopt_visual_grants(c, root)
    _unlink(c, root, f"grant:{scope}")
    c.execute("INSERT INTO visual_scoped_grants (root_id, remaining, explicit, scope) VALUES (?,1,0,?) "
              "ON CONFLICT(root_id, scope) DO UPDATE SET remaining=1", (root, scope))


def _allow_plan(c, root: str) -> None:
    """One planning doc for an ask plans.begin is opening, inside its transaction. Unlike _grant it
    leaves the words linked to the ask, so spending the permission spends them too."""
    c.execute("INSERT INTO visual_scoped_grants (root_id, remaining, explicit, scope) VALUES (?,1,0,'plan') "
              "ON CONFLICT(root_id, scope) DO UPDATE SET remaining=1", (root,))


def _keep_failed_ask(c, root: str, asked_at: float) -> None:
    """The person did ask: one proposal may still write it, whatever becomes of other drafts.
    A cancel in chat deletes it, and it lasts as long as their typed words do."""
    c.execute("INSERT INTO visual_person_words (root_id, words, staged, created_at, source) VALUES (?,'',0,?,?)",
              (root, asked_at, FAILED_PLAN))


def move_consent(c, old_root: str, new_root: str) -> None:
    """In the transaction that moves the session's unread mail in a provider
    switch: what the person agreed to be shown, and the words that can still
    ask for it, go to the supervisor that will read the request. A plan's
    grant goes with its plan (sessions._move_plans)."""
    adopt_visual_grants(c, old_root)
    if c.execute("SELECT 1 FROM visual_scoped_grants WHERE root_id=? AND scope='visual' AND remaining>0",
                 (old_root,)).fetchone():
        adopt_visual_grants(c, new_root)
        _unlink(c, new_root, "grant:visual")
        c.execute("UPDATE OR REPLACE visual_scoped_grants SET root_id=? WHERE root_id=? AND scope='visual'",
                  (new_root, old_root))
    c.execute("UPDATE visual_person_words SET root_id=? WHERE root_id=? AND source IS NOT 'grant:plan'",
              (new_root, old_root))


# Conversational lead-ins before an ask: "ok then", "alright so", "hey, just".
_LEAD_IN = r"(?:(?:ok|okay|alright|so|then|fine|just|now|hey)\W+)*"
# Up to two filler words between an article and the named artifact ("a fucking planning doc"). Negations,
# "make sure" and function words ("a summary of planning doc") are not filler, so they still stop the match.
_FILLER = (r"(?:(?!(?:not|no|nor|never|sure|dont|don|do|won|cant|cannot|of|for|about|on|to|from|with|in|and|or|"
           r"that|which)\b)\w+\s+){0,2}")
_REQUEST = re.compile(
    _LEAD_IN + r"(?:(?:can|could|would|will) you\s+)?(?:please\s+)?"
    r"(?:visualize\b|(?:(?:make|create|show|draw|build|generate|render)\s+(?:(?:me|us)\s+)?|"
    r"(?:I want|I'd like|I would like)\s+)"
    r"(?:(?:a|an|the|this|that)\s+)?(?:(?:simple|interactive|quick|small|new)\s+)*"
    + _FILLER +
    r"(?P<artifact>visual(?:ization)?|diagram|chart|mockup|planning doc(?:ument)?|plan document)\b|render\b)", re.I)
# "show me the flow visually": a plain object phrase, no joining word that could add a second instruction.
_SHOW_VISUALLY = re.compile(r"(?:(?:can|could|would|will) you\s+)?(?:please\s+)?show\s+(?:me|us)"
                            r"(?:\s+(?!(?:and|then|also|but|so|while|or|plus)\b)[\w'.,/-]+){1,20}\s+visually[.!?]*", re.I)
_ASK_YOU_TO = (r"(?:i|we)(?:\s+(?:(?:obviously|really|just|literally|clearly)\s+)*(?:want|need)"
               r"|(?:['’]?d| would)\s+like)\s+you\s+to")
# Plan wordings: a writing verb plus the plan, or "plan it first". A bare "plan" needs the verb, so
# "I want the plan to use X" and "the plan looks good" grant nothing; a purpose clause is fine.
_PLAN_REQUEST = re.compile(
    _LEAD_IN + r"(?:"  # one group, so the lead-in reaches every alternative
    r"(?:(?:can|could|would|will) you\s+)?(?:please\s+)?"
    r"(?:(?:(?:help\s+(?:me|us)|" + _ASK_YOU_TO + r")\s+)?"
    r"(?:write|draft|prepare|put together|draw up|do|make|create|build)\s+(?:(?:me|us)\s+)?(?:up\s+)?"
    r"(?:(?:a|an|the|my|our)\s+)?"
    # Up to two filler words ("a fucking plan", "a quick simple plan") may come before the plan.
    r"" + _FILLER + r"(?:planning doc(?:ument)?|plan doc(?:ument)?|plan)\b"
    r"|plan\s+(?:it|this|that)\s+first\b)"
    # "I want / I need / I'd like / we need / give me a plan": the article is required, so "I want the plan to
    # use X" grants nothing.
    r"|(?:i(?:['’]?d| would)?\s+(?:want|need|like)|we\s+need|give\s+(?:me|us))\s+(?:a|an|another|my|our)\s+"
    r"" + _FILLER + r"(?:planning doc(?:ument)?|plan doc(?:ument)?|plan)\b"
    # "let's make a plan", "lets draft a planning doc": the verb takes a named plan with its article.
    r"|(?:let['’]?s|let us)\s+(?:(?:first|now|just|please)\s+)*"
    r"(?:make|write|draft|prepare|draw up|create|put together)\s+(?:up\s+)?(?:a|an|another|my|our)\s+"
    r"" + _FILLER + r"(?:planning doc(?:ument)?|plan doc(?:ument)?|plan)\b"
    # Planning as the activity: "let's plan this", "can we plan first", "I want to plan the X feature",
    # "let's think through the design", "plan this out", "go into planning mode". The sentence must open
    # with the ask, so "the plan looks good" and "I don't want to plan" grant nothing.
    r"|(?:(?:let['’]?s|let us|(?:can|could|shall|should) we|we (?:should|need to|must)|"
    r"i(?:['’]d| would)? (?:want|like|need) to|i(?:['’]d| would)? (?:want|like) us to)"
    r"\s+(?:(?:first|now|just|really|please)\s+)*"
    r"(?:plan\b|think\s+(?:through|over|out)\b|think\s+about\s+the\s+(?:design|approach)\b|map\s+(?:it|this|things)?\s*out\b))"
    r"|(?:(?:can|could|would|will) you\s+)?(?:please\s+)?(?:"
    r"plan\s+(?:it|this|that|things|everything)\s+out\b"
    r"|plan\s+(?:it|this|that)(?:\s+please)?\W*$"
    r"|(?:(?:go|switch|move|get)\s+(?:in)?to|enter|start|use|open|turn on)\s+(?:the\s+)?plan(?:ning)?\s+(?:mode|view)\b"
    r"|plan(?:ning)?\s+(?:mode|view)(?:\s+(?:please|now|first))?\W*$))", re.I)
# The request match ends at the artifact, before whatever follows it ("for billing", "shorter").
_DEFINITE_PLAN = re.compile(
    r"\b(?P<article>the|this|that|my|our|existing|current|previous)\s+"
    r"(?P<topic>(?:\w+\s+)*)plan(?:ning)?(?:\s+doc(?:ument)?)?$", re.I)
# request_intent: the words fit a new plan and a change to one the session has. Also those words' ``source``.
UNDECIDED = "undecided"
# The agent_marks kind holding when the person last called a plan off in chat.
PLAN_CANCEL_MARK = "plan_cancelled_at"
# The ``source`` of a wordless row standing for one ask whose draft failed to open: it allows one plan.
FAILED_PLAN = "failed_plan"


def _plan_scope(ask: re.Match[str], standing: bool = True) -> str | None:
    """What a plan ask means in a session that has plans: "plan" (a new one),
    None (it is about one the session has) or ``UNDECIDED``. ``standing``: one of them
    is unapproved, so words about "the plan" may change it."""
    if re.search(r"\bplan(?:ning)?\s+view\b", ask[0], re.I):
        return None
    named = _DEFINITE_PLAN.search(ask[0])
    if not named or not standing and re.search(rf"\b(?:{intent.PLAN_VERBS})\b", ask[0][:named.start()], re.I):
        return "plan"
    topic, rest = named["topic"].strip().lower(), ask.string[ask.end():]
    clause = re.match(r"\s+(?:for|about|on)\s+\S", rest, re.I)
    if (named["article"].lower() not in ("the", "our", "my") or not (topic or clause)
            or topic in {"existing", "current", "previous", "approved"}):
        return None
    action = ask[0][:named.start()]
    # "Make the plan for the search feature" and "make the plan for billing shorter" differ only in
    # what their last words mean, which no pattern here can tell: the supervisor reads them in context.
    # With no such clause, words after the name ("make the billing plan shorter") change that plan,
    # unless they only say when.
    ends = re.match(r"(?:\s+(?:please|now|first|next|today|tonight|tomorrow))*\s*(?:[^\w\s]|$)"
                    r"|\s+(?:before|after|when|once|then)\b", rest, re.I)
    return UNDECIDED if (clause or ends) and re.search(rf"\b(?:{intent.PLAN_VERBS})\b", action, re.I) else None


_CANCEL_LEAD = r"(?:(?:ok|okay|alright|so|then|fine|just|now|hey|oh|ah|hmm|well|actually|sorry|no|nope|wait|please)\W+)*"
_CANCEL_ARTIFACT = (r"(?:visual(?:ization)?s?|diagrams?|charts?|mockups?|planning doc(?:ument)?s?|plan docs?|"
                    r"plan document|plan(?:ning)?\s+(?:mode|view)s?|plans?|request)\b")
# Names the artifact, or says not to make it: a cancel in any clause of a message.
_CANCEL_REQUEST = re.compile(
    _CANCEL_LEAD + r"(?:(?:cancel|stop|skip|drop|scratch|never\s*mind|forget(?:\s+about)?)\s+(?:(?:the|this|that|my)\s+)?" + _CANCEL_ARTIFACT
    + r"|(?:don['’]?t|do not)\s+(?:make|create|show|draw|build|generate|render|write|draft|prepare|put together|draw up)\b"
    r"(?:\s+(?:me|us|a|an|the|it|this|that))*(?:\s+" + _CANCEL_ARTIFACT + r"|\W*$)"
    r"|(?:don['’]?t|do not)\s+(?:plan|think\s+(?:through|over|out))\b"
    r"|(?:don['’]?t|do not)\s+do\s+(?:(?:a|an|the)\s+)?" + _CANCEL_ARTIFACT + r"|no\s+(?:need\s+for\s+)?(?:(?:a|an|the)\s+)?" + _CANCEL_ARTIFACT + ")", re.I)
# Says only "stop", or "never mind I found it": it cancels unless a new ask follows, as in "never mind, render it".
_CANCEL_BARE = re.compile(_CANCEL_LEAD + r"(?:(?:never\s*mind|nvm)\s+(?:i|i['’]m|i['’]ve|we|we['’]re|it['’]s|its|got|found|figured|all)\b"
                          r"|(?:never\s*mind|nvm|forget\s+(?:it|that|about\s+it)|scratch\s+that|"
                          r"cancel\s+(?:it|that)|don['’]?t(?:\s+bother)?|stop|ignore)(?:\s+(?:it|that|this))?\W*$)", re.I)
# What a cancel names when it isn't the plan: calling those off leaves the plan alone.
_NOT_THE_PLAN = re.compile(r"\b(?:visual\w*|diagrams?|charts?|mockups?|renders?|drawings?|sketch\w*)\b", re.I)
_ASKS_AGAIN = re.compile(r"(?:(?:please|just|then|instead|but|and|so|ok|okay|now|(?:can|could|would|will) you)\W+)*"
                         r"(?:render|draw|visuali[sz]e|mock|display|show\s+(?:me|us|it|that|this)|(?:can|could) i see|let me see"
                         r"|(?:make|create|build|generate)\s+(?:(?:me|us|a|an|the|this|that)\s+)*" + _CANCEL_ARTIFACT + r")\b", re.I)
_COURTESY = re.compile(r"(?:thanks|thank you|thx|please|sorry)\W*$", re.I)
_CLAUSES = re.compile(r"(?<=[.!?,;:])\s+|[…。！？，；、]+\s*|\s+[-–—]+\s+|[–—]+\s*|\n+")
# "should you not…" / "shouldn't you…" ask why something hasn't been done: a request, not a negation.
_ASKING = "".join(f"(?<!{a} you )" for a in ("should", "can", "could", "would", "will"))
_NOT = (r"(?<!why )\b(?:" + _ASKING + r"not|never|cannot|without|avoid|stop|no need to|rather than|instead of|"
        r"(?:do|does|did|must|need)n['’]?t|(?:should|ca|could|wo|would)n['’]?t(?! you))"
        r"(?: (?:ever|even|bother|need|needed|want|wanted|have|ask|asked|try|go|to|you|i|me|us|just|really|please|actually|yet))*")
_NEGATED = re.compile(_NOT + " $")     # just before a quote it takes the quote back: "don't ever <quote>"
_NEGATES = re.compile(_NOT + r" \w")    # the quote carries its own "don't"
_NEGATION_REACH = 200                   # characters before a quote that can negate it
# Words someone is mentioning, not saying. An unclosed mark runs to the end; ' inside a word is an apostrophe.
_QUOTED = re.compile("|".join(f"{o}[^{c}]*(?:{c}|$)" for o, c in ('""', "``", "“”", "«»", "「」", "『』", "„“"))
                     + r"|‘(?:[^’]|’(?=\w))*(?:’(?!\w)|$)"
                     + r"|(?<!\w)'(?:[^']|'(?=\w))*'(?!\w)"
                     + r"|(?<!\w)'(?!\d|(?:em|n|cause|tis|twas)\b)(?:[^']|'(?=\w))*$")
_ASK_LEAD = (r"(?:(?:please|kindly|just|then|now|ok|okay|yes|so|and|maybe|perhaps|hey|go ahead and|how about|what about|why not|"
             r"why don['’]t you|(?:can|could|would|will) you|would you mind|do you mind|mind|is it possible to|are you able to|"
             r"i(?:['’]d| would)? (?:want|like|love|need)(?: you)? to|let['’]?s)\W+)*")
# How a quote that holds a quoted name has to open: as a direct request, however polite. Anything else
# ("he said", "the render log contains") is refused; the agent can still quote the person's plain words.
_ASKS_FOR = re.compile(_ASK_LEAD + r"(?:(?:(?:render|draw|sketch|show|mock|display|preview|build|plot|chart|diagram)(?:ing)?|"
                       r"mak(?:e|ing)(?! sure)|creat(?:e|ing)|generat(?:e|ing)|visuali[sz](?:e|ing)|illustrat(?:e|ing))\b"
                       r"|(?:let (?:me|us)|let['’]?s|can i|could i|may i|i(?:['’]d| would)? (?:want|like|love) to)\W+(?:see|view)\b)", re.I)
_IDEOGRAPH = re.compile(r"[぀-ヿ㐀-鿿豈-﫿]")


def _cancels(text: str) -> bool:
    """Whether the person is calling off a visual, in whatever words."""
    clauses = [c for c in _CLAUSES.split(text.strip()) if c.strip() and not _COURTESY.fullmatch(c)]
    if any(_CANCEL_REQUEST.match(c) for c in clauses):
        return True
    bare = [i for i, c in enumerate(clauses) if _CANCEL_BARE.match(c)]
    return bool(bare) and not any(_ASKS_AGAIN.match(c) for c in clauses[bare[-1] + 1:])


def request_intent(text: str, *, existing_plan: bool = False, standing: bool = True) -> str | None:
    """What a sentence of the person's own message asks for ("visual" or "plan"), if one does.

    A recognized request authorizes one, whatever surrounds it: there is no
    second confirmation. Whether they really meant it now is the agent's to
    judge; an explicit cancel (``_cancels``) still takes it back.
    ``existing_plan``: the session has plans, so words about one of them ask
    for nothing new, and words that fit both readings are ``UNDECIDED``,
    unless another sentence asks outright.
    """
    scope = None
    for sentence in re.split(r"(?<=[.!?…])\s+|\n+", text.strip()):
        for start in _ask_starts(sentence):
            part = sentence[start:]
            match = _REQUEST.match(part)
            if match and not (match["artifact"] or "").lower().startswith(("planning", "plan ")):
                scope = "visual"
            elif plan := match or _PLAN_REQUEST.match(part):
                asks = _plan_scope(plan, standing) if existing_plan else "plan"
                if asks == "plan" or scope is None:
                    scope = asks
            elif _SHOW_VISUALLY.fullmatch(part):
                scope = "visual"
    return scope


# Where a fresh ask can begin inside a sentence: after a comma, "no", "I said", "I literally said", or
# "but"; and at "I want / I need / I'd like", including "I obviously want you to".
_RESTART = re.compile(r"(?:[,;:]\s*|\b(?:(?:i|we)\s+(?:(?:just|literally|already|clearly|really|only)\s+)*(?:said|asked|meant)\W+"
                      r"|(?:no|nope|but|instead|rather)\W+))", re.I)
_ASK_BEGIN = re.compile(r"\b(?=(?:" + _ASK_YOU_TO +
                        r"|i(?:['’]?d| would)?\s+(?:want|need|like)|we\s+need|give\s+(?:me|us))\b)", re.I)


_CONDITIONAL = re.compile(r"\W*(?:when|once|if|after|until|before|unless|as soon as|whenever)\b", re.I)


def _ask_starts(sentence: str) -> list[int]:
    starts = {0}
    if _CONDITIONAL.match(sentence):    # "When I approve, render it" defers the ask: no fresh start at the comma
        return [0]
    starts.update(m.end() for m in _RESTART.finditer(sentence))
    # "do not give me a plan" keeps its negation: no fresh start right after one.
    starts.update(m.start() for m in _ASK_BEGIN.finditer(sentence)
                  if not _NEGATED.search(sentence[:m.start()].rstrip() + " "))
    return sorted(starts)


def begin_input(db: DB, agent: Agent, expires_at: float | None = None) -> int:
    """A new authenticated terminal observer supersedes earlier observers."""
    with db.tx() as c:
        if expires_at is not None and time.time() >= expires_at:
            raise ServiceError("stale", "this input observation expired", 409)
        row = c.execute("INSERT INTO visual_input_state (root_id,generation,sequence,observer) VALUES (?,1,0,1) ON CONFLICT(root_id) "
                        "DO UPDATE SET generation=generation+1, observer=generation+1, sequence=0 RETURNING generation",
                        (agent.id,)).fetchone()
        return row["generation"]


def refresh_input(db: DB, agent: Agent, observer: int, submitted_at: float, expires_at: float | None = None) -> int:
    """Read the current message context without replacing the terminal's registration.

    A direct message invalidates old context snapshots, while the same open
    terminal can snapshot the new context for its next submission. The original
    submission timestamp must survive refresh, including delayed dispatch: a
    refresh cannot relabel old input with a later direct message's context. A replaced
    terminal cannot acquire a fresh context using its old observer identity.
    """
    with db.tx() as c:
        if expires_at is not None and time.time() >= expires_at:
            raise ServiceError("stale", "this input observation expired", 409)
        row = c.execute("SELECT generation,invalidated_at FROM visual_input_state WHERE root_id=? AND observer=?",
                        (agent.id, observer)).fetchone()
        if row is None:
            raise ServiceError("stale", "this terminal observer was superseded", 409)
        if submitted_at <= row["invalidated_at"]:
            raise ServiceError("stale", "this submission predates a direct person message", 409)
        return row["generation"]


def person_spoke(db: DB, agent: Agent, text: str, *, expires_at: float | None = None,
                 observation: tuple[int, int] | None = None, submitted_at: float | None = None,
                 fold_only: bool = False, typed: bool = False, cli_prompt: bool = False,
                 said_at: float | None = None, mid_turn: bool = False, carries_delivery: bool = False,
                 staged_only: bool = False, fold_visuals: bool = True, launch: bool = False) -> None:
    """Called only for authenticated person input, never for agent messages.

    ``typed``: the app watched the person key in all of ``text`` themselves.
    Only then can its words back a publish_visual ``asked``. ``cli_prompt``:
    this is a CLI hook's report of ``text``, which makes words the app staged
    for this same prompt quotable. ``said_at``: when the person sent ``text``,
    if that was earlier than now (a message read back after the fact): a cancel
    then ends only the words they typed before it. ``mid_turn``: the CLI took
    ``text`` into a turn still running, so it was sent before the agent had
    finished asking anything: it answers no offer. ``carries_delivery``: the
    person typed onto a brindle delivery. Only their reply is passed here,
    but the app's mark for that mixed Enter (see keep_typed) can't stand for it.
    ``staged_only``: a repeated report from a rollout only confirms an input
    still staged, atomically, so concurrent hooks cannot renew its grant.
    ``launch``: the prompt the session starts with, which its CLI's prompt hook
    reports again. Each fresh ask for a plan opens a plan of its own; another
    report of a message that has one (plans.already_asked) grants nothing."""
    from brindle import model_choice, plans, sessions

    visual_input_enabled = visuals.enabled()
    root, ws = visuals._session(db, agent)
    if root.id != agent.id:
        return
    message_at = said_at if said_at is not None else submitted_at
    if message_at is None:
        message_at = time.time()
    scope = request_intent(text) if visual_input_enabled else None
    closed_prompts = []
    called_off = None
    prefetch = None
    own_words = repeated = False
    with db.tx() as c:
        if (live := db.live_recipient_tx(c, root.id)) != root.id:
            root = db.get_agent(live)       # a provider switch moved the session, and this message with it
        if staged_only:
            if message_at <= time.time() - FOLD:
                return
            matching = c.execute(
                "SELECT 1 FROM visual_person_words WHERE root_id=? AND staged=1 AND words=? "
                "AND created_at<? AND created_at>?",
                (root.id, _words(text), message_at + SAID_AT_TICK, time.time() - FOLD)).fetchone()
            if not matching:
                own_words = _fill_mark(c, root.id, text, said_at)
                if not own_words:
                    return
        if expires_at is not None and time.time() >= expires_at:
            raise ServiceError("stale", "this input observation expired", 409)
        if observation is not None:
            generation, sequence = observation
            changed = c.execute("UPDATE visual_input_state SET sequence=? WHERE root_id=? "
                                "AND generation=? AND sequence<? AND invalidated_at<?",
                                (sequence, root.id, generation, sequence, submitted_at)).rowcount
            if not changed:
                raise ServiceError("stale", "this input observation was superseded", 409)
        else:
            # Invalidate snapshots taken before this message, retaining the
            # open observer and its sequence ordering for future submissions.
            c.execute("INSERT INTO visual_input_state (root_id,generation,sequence,observer,invalidated_at) "
                      "VALUES (?,1,0,0,?) ON CONFLICT(root_id) DO UPDATE SET "
                      "generation=generation+1, invalidated_at=MAX(invalidated_at,excluded.invalidated_at)",
                      (root.id, wall_clock()))
        if visual_input_enabled and not fold_only:
            take_turn(c, root.id)   # a model call reading earlier messages sees it came in
        if visual_input_enabled and not mid_turn:
            c.execute("UPDATE visual_offers SET state='answered', changed_at=? WHERE root_id=? AND state='open'",
                      (time.time(), root.id))
        if visual_input_enabled and fold_visuals:
            closed_prompts = visuals.answered_in_chat(c, root.id, message_at, text)
        cancelled = not fold_only and _cancels(text)
        relaunched = False
        if cli_prompt and said_at is None and (launched := db.mark(root.id, LAUNCH_ASK_MARK)) is not None:
            # The first prompt the CLI's hook reports is the one the session was launched with.
            relaunched = launched == _words(text)
            db.set_mark(root.id, LAUNCH_ASK_MARK, None)
        if typed and not fold_only:
            own_words = cancelled or not visual_input_enabled or _keep_words(c, root.id, text) is None
        elif cli_prompt and not carries_delivery:
            confirmed = c.execute("UPDATE visual_person_words SET staged=0 WHERE id=(SELECT MAX(id) FROM visual_person_words "
                                  "WHERE root_id=? AND words=? AND staged=1 AND created_at<?)",
                                  (root.id, _words(text), time.time() if said_at is None else said_at + SAID_AT_TICK)).rowcount
            if not confirmed and not staged_only:
                confirmed = _fill_mark(c, root.id, text, said_at)
            own_words = own_words or bool(confirmed)
        elif carries_delivery:
            c.execute("UPDATE visual_person_words SET source='pasted' WHERE root_id=? "
                      "AND staged=1 AND words='' AND created_at<=?", (root.id, message_at))
        if own_words and not fold_only:
            model_choice.note_person_words(c, root.id, text, message_at)
        if cancelled:
            c.execute("DELETE FROM visual_person_words WHERE root_id=? AND words=?", (root.id, _words(text)))
        if not visual_input_enabled:
            return
        if cancelled:
            adopt_visual_grants(c, root.id)
            names_plan = bool(re.search(r"\bplan|think\b", text, re.I))
            names_visual = bool(_NOT_THE_PLAN.search(text))
            spare = "visual" if names_plan and not names_visual else "plan" if names_visual and not names_plan else ""
            if names_plan or (not spare and _plan_wanted(c, root.id)):
                called_off = plans.draft_to_cancel(db, root.id)     # picked under the same write lock
            c.execute("DELETE FROM visual_scoped_grants WHERE root_id=? AND scope!=?", (root.id, spare))
            if spare != "plan":     # plans.begin opens nothing for an ask sent before this
                db.set_mark_tx(c, root.id, PLAN_CANCEL_MARK, repr(message_at))
            cutoff = time.time() if said_at is None else min(said_at, time.time())
            c.execute("DELETE FROM visual_person_words WHERE root_id=? AND created_at<=? "
                      "AND (source IS NULL OR source!=?)", (root.id, cutoff, f"grant:{spare}"))
        # Tie the words to what this message raises, so one spends the other.
        # A cancel in the same message wins over the request it calls off.
        if not fold_only and scope and not cancelled:
            repeated = scope == "plan" and (relaunched or plans.already_asked(c, root.id, message_at))
            if scope == "plan" and not repeated and c.execute(
                    "SELECT 1 FROM plans WHERE root_id=? LIMIT 1", (root.id,)).fetchone():
                # Like an echo, a reference must leave neither a draft nor words
                # that a later proposal can spend as a fresh request.
                scope = request_intent(text, existing_plan=True,
                                       standing=bool(sessions.live_plans(db, root.id, sessions.UNAPPROVED_PLAN_STATES)))
                repeated = scope is None
            if launch and scope == "plan":
                db.set_mark(root.id, LAUNCH_ASK_MARK, _words(text))
            if repeated:
                c.execute("DELETE FROM visual_person_words WHERE root_id=? AND words=? AND staged=0 AND source IS NULL",
                          (root.id, _words(text)))
            elif scope == UNDECIDED:
                # No draft and no grant: brindle.intent reads these words if the supervisor proposes
                # a new plan, and they can back only one on the subject they name. So they are kept
                # even if only the CLI's hook reported them, once however many reports there are.
                c.execute("DELETE FROM visual_person_words WHERE root_id=? AND words=? AND source=?",
                          (root.id, _words(text), UNDECIDED))
                if not own_words:
                    own_words = _keep_words(c, root.id, text, created_at=message_at) is None
                _link(c, root.id, text, UNDECIDED)
            else:
                if scope != "plan":     # a plan ask grants nothing yet: plans.begin does
                    _grant(c, root.id, scope)
                else:
                    intent.settle_for_clear_ask(c, root.id, text)
                _link(c, root.id, text, f"grant:{scope}")
        if not fold_only and not cancelled and own_words and not repeated and scope in (None, UNDECIDED):
            prefetch = intent.prefetch_kinds(text)
            if prefetch and not cli_prompt:
                messages = intent.recent_words(c, root.id)
            intent_turn = intent.read_turn(c, db.path, root.id)
    if prefetch:
        if cli_prompt:
            intent.prefetch_from_hook(intent_turn, prefetch)
        else:
            intent.prefetch(intent_turn, [row["words"] for row in messages], prefetch)
    for visual_id, rev in closed_prompts:
        bus.publish(db, "visual.dismissed", repo_root=ws.repo_root, root_id=root.id,
                    visual=visual_id, rev=rev, visual_rev=rev)
    bus.publish(db, "visual.offer_resolved", repo_root=ws.repo_root, root_id=root.id)
    if not fold_only and (scope == "plan" or cancelled):
        if cancelled:
            if called_off:
                plans.cancel_draft(db, root.id, called_off)
        elif not repeated:
            # The ask opens its plan at once, an empty draft the supervisor fills.
            plans.begin(db, root.id, asked_at=message_at)


def take_turn(c, root: str) -> int:
    """Count a person message in: the session's turn, one more each message."""
    return c.execute("INSERT INTO visual_person_turns (root_id, turn) VALUES (?,1) ON CONFLICT(root_id) "
                     "DO UPDATE SET turn=turn+1 RETURNING turn", (root,)).fetchone()[0]


def keep_typed(db: DB, agent: Agent, text: str | None, expires_at: float, submitted_at: float,
               typed: bool = True) -> None:
    """The app watched the person key in ``text``, for a CLI whose prompt hook
    can't say what was typed. The report must reach this handler before the app's
    deadline. An exact draft can then wait for the write lock, provided newer
    person input hasn't invalidated it. Only the CLI confirming it took in that
    prompt makes the staged words quotable, in the transaction that raises any
    grant, so a message can't be spent twice.

    ``text`` None: the person sent it with their own keys, nothing pasted, but
    the app can't say what it says: a suggestion of the CLI's they accepted
    (Tab, or Enter on an empty box), or an edit the app can't follow. It stages
    a mark the prompt's own hook fills in with what it says. ``typed`` False:
    an Enter that sent something not typed (a paste), staged too, so the order
    of Enters is known and a paste's prompt can't take another Enter's mark."""
    # Each refusal goes to the debug log (why and how late, never the words), so a real one can be seen.
    root, _ = visuals._session(db, agent)
    if root.id != agent.id:
        return _typed_refused(agent, "not a session's root")
    received_at = now = time.time()
    exact = typed and text is not None
    try:
        if received_at >= expires_at:
            raise ServiceError("stale", "this input observation expired", 409)
        with db.tx() as c:
            now = time.time()
            # An exact draft can still be matched against its prompt when the
            # write lock outlasts the app's hold on Enter. Bare marks depend on
            # being written in Enter order, so keep their in-transaction deadline.
            if not exact and now >= expires_at:
                raise ServiceError("stale", "this input observation expired", 409)
            state = c.execute("SELECT invalidated_at FROM visual_input_state WHERE root_id=?", (root.id,)).fetchone()
            if state and submitted_at <= state["invalidated_at"]:
                raise ServiceError("stale", "this submission predates a direct person message", 409)
            if not typed or text is None:
                # An entry in the order of Enters: the prompt each stands for claims it (see _fill_mark).
                kind = "pasted" if not typed else "unseen" if root.status == "idle" else "unseen-busy"
                c.execute("INSERT INTO visual_person_words (root_id, words, source, staged, created_at) "
                          "VALUES (?,'',?,1,?)", (root.id, kind, now))
                kept = None
            else:
                kept = _keep_words(c, root.id, text, staged=True, created_at=received_at)
    except ServiceError as e:
        _typed_refused(agent, e.message, late_by=round(now - submitted_at, 3))
        raise
    if kept is not None:
        _typed_refused(agent, kept)


def _fill_mark(c, root: str, text: str, said_at: float | None) -> bool:
    """The Enter reported last before this prompt was sent (see keep_typed) is the one that sent it. If
    its words were unseen but typed, keep what the prompt says, if that can be kept. That entry and any
    before it are used up; a later Enter's entry is left for its own prompt, so messages a running turn
    takes in together each find their own. ``said_at``: when the prompt was sent, if the CLI says;
    else now, and then only an Enter made while the agent was idle counts: a message queued during a
    turn and sent after it can't be told apart from the others queued with it. Only a recent Enter
    counts: one that sent no prompt (a menu's) can't stand for a later prompt whose report was lost.
    Returns whether the mark supplied typed words. A busy mark without a send
    time is retained until the transcript can disambiguate it."""
    at = time.time() if said_at is None else said_at
    # A CLI's send time is cut to its clock's tick: the prompt went in somewhere in [said_at, said_at + tick),
    # so an Enter reported at said_at + tick or later came after it.
    before = "created_at<=?" if said_at is None else "created_at<?"
    entries = c.execute("SELECT id, source, created_at FROM visual_person_words WHERE root_id=? AND staged=1 "
                        f"AND words='' AND {before} AND created_at>? ORDER BY id DESC LIMIT 2",
                        (root, at if said_at is None else at + SAID_AT_TICK, at - MARK_WINDOW)).fetchall()
    if not entries:
        return False
    entry = entries[0]
    if entry["created_at"] > at and len(entries) > 1:
        return False   # it fell in the tick the prompt went in: this Enter or the one before may have sent it
    if entry["source"] == "unseen-busy" and said_at is None:
        return False
    c.execute("DELETE FROM visual_person_words WHERE root_id=? AND staged=1 AND words='' AND id<=?",
              (root, entry["id"]))
    if entry["source"] == "unseen" or (entry["source"] == "unseen-busy" and said_at is not None):
        return _keep_words(c, root, text) is None
    return False


def _typed_refused(agent: Agent, why: str, **detail) -> None:
    debuglog.record("visuals", "warning", f"typed words refused: {why}", {"agent": agent.id, **detail})


def purge_words(db: DB) -> None:
    """Drop typed messages past their window, whether or not anyone types again."""
    cutoff = time.time() - FOLD
    if db.conn.execute("SELECT 1 FROM visual_person_words WHERE created_at<=? LIMIT 1", (cutoff,)).fetchone():
        with db.tx() as c:
            c.execute("DELETE FROM visual_person_words WHERE created_at<=?", (cutoff,))


def _words(text: str) -> str:
    """Differences of case and whitespace only: everything else has to match."""
    return " ".join(text.split()).casefold()


def _word_count(words: str) -> int:
    """Real words only: punctuation isn't one, and each ideograph is (those scripts use no spaces)."""
    return sum(len(_IDEOGRAPH.findall(w)) or any(ch.isalnum() for ch in w) for w in words.split())


def word_quote(quote: str) -> re.Pattern:
    """Match a literal quote at word boundaries."""
    return re.compile(rf"(?<!\w){re.escape(quote)}(?!\w)")


def _keep_words(c, root: str, text: str, staged: bool = False, *, created_at: float | None = None) -> str | None:
    """Keep a typed message for ``asked`` to be checked against, briefly. Why it wasn't kept, if it wasn't."""
    now = time.time()
    words = _words(text)
    unkept = ("too few words" if not words else "too long" if len(words) > MAX_KEPT_CHARS
              else "it looks like a secret" if visuals.secret_finding(text, "the message") else None)
    if unkept is None:
        c.execute("INSERT INTO visual_person_words (root_id, words, staged, created_at) VALUES (?,?,?,?)",
                  (root, words, int(staged), now if created_at is None else created_at))
    c.execute("DELETE FROM visual_person_words WHERE created_at<=?", (now - FOLD,))
    c.execute("DELETE FROM visual_person_words WHERE root_id=? AND id NOT IN "
              "(SELECT id FROM visual_person_words WHERE root_id=? ORDER BY id DESC LIMIT ?)",
              (root, root, MAX_KEPT_MESSAGES))
    return unkept


def _says_it_themselves(words: str, span: tuple[int, int], mentioned: list[tuple[int, int]]) -> bool:
    """A quote may hold a whole quoted name if it opens as a request, but not begin
    or end inside one, and enough of it must be the person's own words outside the marks."""
    begin, end = span
    own, at = [], begin
    for start, stop in mentioned:
        if stop <= begin or start >= end:
            continue
        if start < begin or stop > end:
            return False
        own.append(words[at:start])
        at = stop
    holds_a_mention = bool(own)
    own.append(words[at:end])
    own_words = _word_count(" ".join(own))
    whole_one_word_message = (begin == 0 and end == len(words) and len(words.split()) == 1
                              and words.isascii() and own_words == 1)
    return (own_words >= MIN_QUOTE_WORDS or whole_one_word_message) and (
        not holds_a_mention or _ASKS_FOR.match(own[0]) is not None)


def _spend_visual_quote(c, root: str, row) -> None:
    if row["source"] == "grant:plan" or request_intent(row["words"]) == "plan":
        raise ServiceError("plan_requested", "the person asked for a plan, not a visual: call propose_plan "
                           "(their request is still unspent)", 409)
    c.execute("DELETE FROM visual_person_words WHERE id=?", (row["id"],))
    if row["source"] == "grant:visual":
        c.execute("DELETE FROM visual_scoped_grants WHERE root_id=? AND scope='visual'", (root,))


def _spend_quote(c, root: str, asked: str, now: float) -> bool:
    """Whether ``asked`` is the person's recent words; the message backing it is used up."""
    quote = _words(asked)
    if not quote or _NEGATES.search(quote):
        return False
    # Whole words, and not a piece cut from "don't render it".
    pattern = word_quote(quote)
    # Undecided words ask about a plan, and may be ones no app watched being typed.
    for row in c.execute("SELECT id, words, source FROM visual_person_words WHERE root_id=? AND staged=0 "
                         "AND source IS NOT ? AND created_at>? ORDER BY id DESC",
                         (root, UNDECIDED, now - FOLD)).fetchall():
        words = row["words"]
        if words == quote and _word_count(quote) == 1:
            mentioned = [q.span() for q in _QUOTED.finditer(words)]
            if mentioned or _NEGATED.search(words) or not _says_it_themselves(words, (0, len(words)), mentioned):
                continue
            _spend_visual_quote(c, root, row)
            return True
        if _word_count(quote) < MIN_QUOTE_WORDS:
            continue
        mentioned = [q.span() for q in _QUOTED.finditer(words)]
        if any(not _NEGATED.search(words[max(0, m.start() - _NEGATION_REACH):m.start()])
               and _says_it_themselves(words, m.span(), mentioned)
               for m in pattern.finditer(words)):
            _spend_visual_quote(c, root, row)
            return True
    if c.execute("SELECT 1 FROM visual_person_words WHERE root_id=? AND staged=1 AND created_at>? AND instr(words, ?)",
                 (root, now - FOLD, quote)).fetchone():
        # The app vouched for these words, but no prompt of the CLI's has said it took that message in.
        debuglog.record("visuals", "warning", "asked words refused: their message is still staged", {"agent": root})
    return False


def authorize(c, root: str, kind: str, *, supervisor: bool, asked: str | None = None,
              answered: str | None = None, consented: bool = False,
              decision: bool = False, visual_id: str | None = None) -> bool:
    """Allow one publication or refuse it, in the publishing transaction.
    Whether the person consented to this one (a quote or a grant).

    ``answered`` is the stored answer of the visual being revised. Revising
    clears it, so an answer allows one revision. ``consented``: the visual
    being revised was published by this supervisor with the person's
    consent, so it stays theirs to update. These and ``asked`` are the
    supervisor's own to use, and none reaches a planning document.
    A supervisor may ask one open decision without consent; that does not
    earn consent for future revisions without a decision."""
    now = time.time()
    if kind == "visual" and decision:
        open_prompt = c.execute(
            "SELECT id FROM visuals WHERE root_id=? AND kind='visual' AND question IS NOT NULL "
            "AND (options IS NOT NULL OR choices IS NOT NULL) AND answer IS NULL AND dismissed_rev < rev AND id != ?",
            (root, visual_id or "")).fetchone()
        if open_prompt:
            raise ServiceError("open_decision_prompt",
                               f"decision prompt {open_prompt['id']} is still open; revise that prompt "
                               "or wait for the person to answer or dismiss it", 409)
    if kind == "visual" and supervisor:
        if consented:
            return True
        if answered and now - json.loads(answered)["at"] < FOLD:
            return False
        if asked is not None:
            adopt_visual_grants(c, root)
            if _spend_quote(c, root, asked, now):
                return True
        if decision:
            return False
    if kind == "plan" and supervisor and visual_id:
        own = c.execute("SELECT p.state, v.title FROM plans p JOIN visuals v ON v.id=p.id WHERE p.id=? AND p.root_id=? "
                        "AND p.state IN ('writing','open','redirected')", (visual_id, root)).fetchone()
        if own is not None:
            # The supervisor's own unapproved plan is not a new doc: it needs no fresh ask. Filling
            # the draft an ask opened spends that ask; a revision leaves one made for another plan.
            if own["state"] == "writing":
                adopt_visual_grants(c, root)
                c.execute("DELETE FROM visual_person_words WHERE root_id=? AND source='grant:plan'", (root,))
                c.execute("UPDATE visual_scoped_grants SET remaining=0 WHERE root_id=? AND scope='plan'", (root,))
            else:
                # An undecided message about this plan meant the change: it can't back a new plan later.
                intent.settle_undecided(c, root, own["title"])
            return True
    consume(c, root, kind)
    return True


def _plan_wanted(c, root: str) -> bool:
    """Whether the person asked for a plan nobody has written yet: a grant, or the draft an ask opened."""
    return c.execute("SELECT 1 FROM visual_scoped_grants WHERE root_id=:root AND remaining>0 AND scope='plan' UNION ALL "
                     "SELECT 1 FROM plans WHERE root_id=:root AND state='writing'", {"root": root}).fetchone() is not None


def consume(c, root: str, kind: str = "visual") -> None:
    adopt_visual_grants(c, root)
    changed = c.execute("UPDATE visual_scoped_grants SET remaining=remaining-1 WHERE root_id=? AND remaining>0 "
                        "AND scope=?", (root, kind)).rowcount
    if not changed:
        if kind == "plan" and c.execute(
                "DELETE FROM visual_person_words WHERE id=(SELECT MIN(id) FROM visual_person_words "
                "WHERE root_id=? AND source=? AND created_at>?)", (root, FAILED_PLAN, time.time() - FOLD)).rowcount:
            return
        if kind == "visual" and c.execute("SELECT 1 FROM visual_scoped_grants WHERE root_id=? AND remaining>0 AND scope='plan'",
                                          (root,)).fetchone():
            raise ServiceError("plan_requested", "the person asked for a plan, not a visual: call propose_plan "
                               "(their request is still unspent)", 409)
        if kind == "plan":
            raise ServiceError("visual_request_required", "a plan needs the person to ask for one, "
                               "or to accept an offer", 403)
        raise ServiceError("visual_request_required",
                           "nothing shows the person asked for this. If they asked to see it, the supervisor "
                           "publishes again with asked=\"...\": their whole message, or at least two of their words, copied exactly from "
                           "one message they typed themselves in the app in the last 30 minutes (not pasted, not "
                           "words they were quoting or saying not to do, and not a message that already allowed a "
                           "publication). Otherwise use offer_visual so they "
                           "can accept an offer, or ask them in text. A worker needs its supervisor to do this "
                           "first.", 403)
    c.execute("DELETE FROM visual_person_words WHERE root_id=? AND source=?", (root, f"grant:{kind}"))
