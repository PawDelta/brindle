"""Draft posts about each new story for the connected accounts.

The model call is a ``DraftWriter`` passed in (a fake in tests). Around it,
drafting is deterministic: only what a source's rule lets be quoted is given
to the writer as quotable (``rules.decide``), the never-quoted kinds are
redacted, the platform's limits and banned phrases are checked, and the
stakes are the highest of the story's baseline, risk flags and the writer's
assessment. The store keeps the source items, revision, content hash and
review outcomes. A failed review holds the draft outside the Inbox.
"""

from __future__ import annotations

import hashlib
import json
import math
import re
import sqlite3
import unicodedata
from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import datetime
from typing import Protocol
from urllib.parse import unquote, urlsplit

from brindle.media import emoji, networks, rules
from brindle.media.clock import Clock
from brindle.media.sources.website import public_web_url
from brindle.media.store import MediaStore
from brindle.media.types import (
    Account, Draft, DraftKind, DraftState, Media, MediaKind, Platform, SourceItem, Stakes, Visibility,
)
from brindle.media.voice import Voice
from brindle.redact import mask


_STAKES = (Stakes.LOW, Stakes.MEDIUM, Stakes.HIGH)
_SENTENCE_END = re.compile(r'(?:(?<=[.!?。！？])|(?<=[.!?。！？]["”’)]))(?=\s|$)')
_CLAIM_BREAK = re.compile(_SENTENCE_END.pattern + r"\s+|\n+")
_URL = re.compile(r"https?://[^\s<>]+", re.I)
_RISK = re.compile(r"\b(?:pricing|price|legal|lawsuit|competitor|security|vulnerability)\b", re.I)
# the queries a page's own address may carry: which page it is, or how a reader got there, each with a plain
# value. An unlisted name, or anything encoded, could be a way in that cannot be told apart from one
_PUBLIC_QUERY = re.compile(r"(?:(?:p|id|page|page_id|post|story|article|v|lang|ref|format|utm_[a-z]+)=[\w.~+-]*(?:&|$))*")
# rules under which a source's address may name what may not be said
_NO_ADDRESS = frozenset({rules.Exclusion.NAMES, rules.Exclusion.ALL_BUT_NUMBERS})


def _postable(link: str) -> bool:
    """Whether a story's own address may be posted: a public web page, with nothing in it that could grant access.
    ``rules.redact`` strips every address quoted from a source's words; this is the one that points at the story."""
    try:
        host = (urlsplit(public_web_url(link)).hostname or "").rstrip(".")
    except ValueError:
        return False
    parts, decoded = urlsplit(link), unquote(link)
    return (not host.endswith(".corp") and not parts.fragment and "=" not in unquote(parts.path)
            and _PUBLIC_QUERY.fullmatch(parts.query) is not None and mask(decoded) == decoded)


@dataclass(frozen=True)
class WriterInput:
    account: Account
    kind: DraftKind
    voice: Voice
    quotable: tuple[SourceItem, ...]      # may be quoted (already redacted)
    background: tuple[SourceItem, ...]    # may inform, never be quoted
    max_chars: int
    topic_focus: str | None = None        # a passage from cleared company evidence
    rewrite_text: str | None = None
    rewrite_problems: tuple[str, ...] = ()


@dataclass(frozen=True)
class WriterOutput:
    text: str
    stakes: Stakes                        # the writer's own assessment; never lowers the baseline
    reasons: tuple[str, ...] = ()
    source_rules: tuple[tuple[str, str | None], ...] = ()  # item and rule used by source_post


class DraftWriter(Protocol):
    def write(self, request: WriterInput) -> WriterOutput | None:
        """One draft for ``request``, or None when there is nothing worth saying."""


@dataclass(frozen=True)
class Evidence:
    id: str
    item: SourceItem
    decision: rules.QuoteDecision
    must_quote: bool = False      # calendar copy drafted from it: it goes out only while the rule says QUOTE
    rule_changed: bool = False
    rule_json: str | None = None

    def can_quote(self) -> bool:
        """Calendar copy needs permission without asking, under the rule used to draft it."""
        return not self.rule_changed and self.decision.outcome is rules.Outcome.QUOTE

    def quotable(self) -> SourceItem | None:
        if self.decision.outcome not in (rules.Outcome.QUOTE, rules.Outcome.ASK):
            return None
        return replace(
            self.item, source_id="", external_id=self.id, author=None, images=(),
            title=rules.redact(self.item.title, self.decision.exclusions),
            text=rules.redact(self.item.text, self.decision.exclusions),
            link=self.item.link if (
                self.item.visibility is Visibility.PUBLIC
                and self.item.link
                and not self.decision.exclusions & _NO_ADDRESS
                and _postable(self.item.link)
            ) else None,
        )


def _rule(raw: str | None, visibility: Visibility) -> rules.QuoteRule:
    if raw is None:
        return rules.default_rule(visibility)
    data = json.loads(raw)
    unlock = data.get("unlock")
    return rules.QuoteRule(
        text=data["text"], mode=rules.QuoteMode(data["mode"]),
        unlock=rules.UnlockEvent(rules.EventKind(unlock["kind"]), unlock["ref"],
                                 unlock.get("source_id")) if unlock else None,
        exclusions=frozenset(rules.Exclusion(value) for value in data.get("exclusions", ())),
        include=tuple(data.get("include", ())), exclude=tuple(data.get("exclude", ())),
    )


def _evidence(row: sqlite3.Row, events: list[rules.Happened], now: datetime, *,
              released_rule: tuple[str, str] | None = None) -> Evidence:
    visibility = (
        Visibility.PUBLIC if row["visibility"] == row["source_visibility"] == Visibility.PUBLIC.value
        else Visibility.PRIVATE
    )
    item = SourceItem(
        row["source_id"], row["external_id"], row["title"], row["text"], row["link"],
        datetime.fromisoformat(row["published_at"]) if row["published_at"] else None,
        row["author"], row["kind"], visibility,
    )
    try:
        rule = _rule(row["rule_json"], visibility)
    except (ValueError, KeyError, TypeError):
        rule = rules.QuoteRule("", rules.QuoteMode.BACKGROUND_ONLY)
    if rule.mode is rules.QuoteMode.AFTER_EVENT and released_rule == (item.source_id, row["rule_json"]):
        rule = replace(rule, mode=rules.QuoteMode.QUOTE_FREELY)
    decision = rules.decide(rule, item, events=events, now=now)
    return Evidence(row["id"], item, decision, rule_json=row["rule_json"])


_SOURCE_ITEMS = (
    "SELECT i.*, s.kind AS connector_kind, s.visibility AS source_visibility, s.rule_json FROM media_source_items i "
    "JOIN media_sources s ON s.id = i.source_id WHERE s.paused = 0"
)
# Whether source item ``i`` is already in a post, a draft or an email.
ITEM_USED = (
    "(EXISTS (SELECT 1 FROM media_drafts d JOIN json_each(d.source_item_ids_json) j "
    "ON j.value = i.id WHERE d.kind IN ('post', 'thread') AND d.state != 'skipped') "
    "OR EXISTS (SELECT 1 FROM media_email_drafts d JOIN json_each(d.source_item_ids_json) j "
    "ON j.value = i.id WHERE d.state != 'skipped') "
    "OR EXISTS (SELECT 1 FROM media_calendar_posts p JOIN json_each(p.details_json, '$.sourceItemIds') j "
    "ON j.value = i.id))"
)


def _events(store: MediaStore) -> list[rules.Happened]:
    return [
        rules.Happened(rules.EventKind(row["kind"]), row["ref"], row["source_id"],
                       datetime.fromisoformat(row["happened_at"]))
        for row in store.conn.execute("SELECT * FROM media_events")
    ]


def composition_evidence(post_id: str, text: str, link: str | None, now: datetime) -> Evidence:
    item = SourceItem("", post_id, "Calendar", text, link, None)
    rule = rules.default_rule(item.visibility)
    return Evidence(post_id, item, rules.decide(rule, item, events=[], now=now))


def draft_evidence(store: MediaStore, draft: Draft, now: datetime, *,
                   released_rule: tuple[str, str] | None = None) -> tuple[Evidence, ...]:
    if draft.kind in (DraftKind.POST, DraftKind.THREAD):
        # Calendar copy uses the person's saved composition as its evidence.
        from brindle.media.calendar import _platform_text

        composition = store.conn.execute(
            "SELECT p.* FROM media_calendar_posts p JOIN media_calendar_slots s ON s.post_id = p.id "
            "WHERE s.draft_id = ?", (draft.id,),      # Review can have moved it to another account than the slot's
        ).fetchone()
        if composition is not None:
            if draft.source_item_ids:
                details = json.loads(composition["details_json"])
                return (composition_evidence(composition["id"], draft.text, composition["link"], now),
                        *required_evidence(store, draft.source_item_ids, now, released_rule=released_rule,
                                           rule_snapshots=details.get("sourceRules", {})))
            if draft.kind is DraftKind.POST:
                text = _platform_text(composition["text"], json.loads(composition["details_json"]),
                                      composition["opening"], draft.platform.value)
                return (composition_evidence(composition["id"], text, composition["link"], now),)
    return source_evidence(store, draft.source_item_ids, now, released_rule=released_rule)


def required_evidence(store: MediaStore, ids: tuple[str, ...], now: datetime, *,
                      released_rule: tuple[str, str] | None = None,
                      rule_snapshots: dict[str, str | None] | None = None) -> tuple[Evidence, ...]:
    """The sources calendar copy was drafted from, each of which must still allow quoting. One that is paused or
    gone stays in the list, as something that may not be quoted."""
    found = {source.id: source for source in source_evidence(store, ids, now, released_rule=released_rule)}
    gone = rules.QuoteDecision(rules.Outcome.BACKGROUND, rules.ALWAYS_EXCLUDED, "The source is unavailable.")
    result = []
    for key in ids:
        evidence = found.get(key) or Evidence(key, SourceItem("", key, "", "", None, None), gone)
        changed = rule_snapshots is not None and (
            key not in rule_snapshots or evidence.rule_json != rule_snapshots[key]
        )
        result.append(replace(evidence, must_quote=True, rule_changed=changed))
    return tuple(result)


def source_evidence(store: MediaStore, ids: tuple[str, ...], now: datetime, *,
                    released_rule: tuple[str, str] | None = None) -> tuple[Evidence, ...]:
    events = _events(store)
    return tuple(
        _evidence(row, events, now, released_rule=released_rule)
        for key in ids
        if (row := store.conn.execute(_SOURCE_ITEMS + " AND i.id = ?", (key,)).fetchone()) is not None
    )


def _normalize(text: str) -> str:
    # NFKC and casefold leave emoji and their ZWJ joins alone; the variation selectors only say text or emoji
    # style, so a banned ❤ matches ❤️ and the other way round
    return " ".join(unicodedata.normalize("NFKC", text).casefold().replace("️", "").replace("︎", "").split())


def _banned(normalized: str, phrase: str) -> bool:
    """Whether ``phrase`` is in ``normalized`` as whole words and whole graphemes: a banned 👍 is not the 👍🏽 or
    the family 👨‍👩‍👧 it only starts or helps to build, and a banned word is not part of a longer one."""
    if not phrase:
        return False
    edges = {0}
    at = 0
    for cluster in emoji.graphemes(normalized):
        at += len(cluster)
        edges.add(at)
    return any(match.start() in edges and match.end() in edges
               for match in re.finditer(r"(?<!\w)" + re.escape(phrase) + r"(?!\w)", normalized))


def _claims(text: str) -> set[str]:
    return {_normalize(part).removesuffix(".") for part in _CLAIM_BREAK.split(text) if part.strip()}


def _links(text: str) -> set[str]:
    return {link.rstrip(".,!?;:)") for link in _URL.findall(text)}


def _length(text: str, platform: Platform) -> int:
    """Each network's own count (see ``emoji``): X weights, Bluesky graphemes, LinkedIn UTF-16, YouTube bytes."""
    return emoji.length(text, platform)


def platform_limit(platform: Platform) -> int:
    return networks.rules_for(platform).max_chars


def fits_platform(text: str, platform: Platform) -> bool:
    return bool(text.strip()) and _length(text, platform) <= platform_limit(platform)


def _format_problems(text: str, platform: Platform, media: tuple[Media, ...],
                     title: str | None) -> tuple[str, ...]:
    problems = networks.media_problems(platform, text, media, title) + networks.copy_problems(platform, text, title)
    if not _normalize(text) or _length(text, platform) > platform_limit(platform):
        problems += ("The draft is empty or exceeds the platform length limit.",)
    return problems


def review(text: str, platform: Platform, voice: Voice, evidence: tuple[Evidence, ...], *,
           media: tuple[Media, ...] = (), title: str | None = None, own: bool = False) -> tuple[str, ...]:
    """Check every claim against complete sentences in permitted evidence.

    Keep the first pass extractive so neither a writer nor its citations can
    certify its own paraphrase of a restricted fact. A network that needs an
    image or video holds a draft without one, with a plain reason. ``own`` is
    text the person saved themselves (see ``review_content``).
    """
    return _format_problems(text, platform, media, title) + tuple(review_content(text, voice, evidence, own=own))


def review_content(text: str, voice: Voice, evidence: tuple[Evidence, ...], *,
                   links: frozenset[str] = frozenset(), claims: bool = True, own: bool = False) -> list[str]:
    """The checks that do not depend on a network: banned phrases, excluded material, and (unless ``claims`` is
    False, as for a subject line) links and claims against the quotable sources. ``own`` is words the person saved:
    they are theirs to state, so they need not be found in a source, but links and material that cannot be quoted
    yet are still refused. ``links`` are addresses that sit outside the text, such as a button's. Email uses this
    too."""
    reasons: list[str] = []
    normalized = _normalize(text)
    if any(_banned(normalized, _normalize(phrase)) for phrase in voice.banned_phrases):
        reasons.append("The draft uses a banned phrase.")
    quoted = [(source, source.quotable()) for source in evidence]
    story_links = {link for _, item in quoted if item and item.link for link in _links(item.link)}

    def without_story_link(match: re.Match) -> str:
        url = match[0].rstrip(".,!?;:)")
        return "link" + match[0][len(url):] if url in story_links else match[0]

    shown = _URL.sub(without_story_link, text)
    if rules.redact(shown, rules.ALWAYS_EXCLUDED).strip() != shown.strip():
        reasons.append("The draft may disclose excluded material.")
    for source, item in quoted:
        if source.rule_changed:
            reasons.append("The source rule changed. Draft this post again.")
            break
        # A tightened rule also refuses the sentences of its source that it now takes something out of.
        own_link = {_normalize(source.item.link)} if source.item.link else set()
        if source.must_quote and (not source.can_quote() or item is None or _claims(text) & (
                _claims(source.item.title) | _claims(source.item.text))
                - _claims(item.title) - _claims(item.text) - own_link):
            reasons.append("The source this was drafted from no longer allows quoting it.")
            break
    if not claims:
        return reasons
    allowed = set()
    allowed_links = set()
    withheld = set()
    for source, item in quoted:
        if item is None:
            withheld.update(_claims(source.item.title) | _claims(source.item.text))
            continue
        allowed.update(_claims(item.title) | _claims(item.text))
        allowed_links.update(_links(item.title) | _links(item.text))
        if item.link:
            allowed.add(_normalize(item.link))
            allowed_links.update(_links(item.link))
    if (_links(text) | set(links)) - allowed_links:
        reasons.append("The draft includes a link outside its quotable sources.")
    found = _claims(text)
    unsupported = found - allowed
    if unsupported & withheld:
        reasons.append("A claim uses a source that cannot be quoted yet.")
    elif not found or (unsupported and not own):
        reasons.append("A claim could not be verified against quotable sources.")
    return reasons


def _fit_post(writer: DraftWriter, request: WriterInput, output: WriterOutput, link: str | None,
              media: tuple[Media, ...], title: str | None, source: Evidence) -> WriterOutput | str | None:
    """Return fitted copy, an omission reason, or None if a model response was unavailable."""
    platform = request.account.platform

    def with_link(text: str) -> str:
        if link and not _URL.search(text):
            linked = f"{text}\n\n{link}"
            if fits_platform(linked, platform):
                return linked
        return text

    original = output.text.strip()
    text, stakes = original, output.stakes
    unavailable = False
    for attempt in range(3):
        outgoing = with_link(text)
        problems = _format_problems(outgoing, platform, media, title)
        if attempt and not problems:
            problems = tuple(review_content(outgoing, request.voice, (source,)))
        if not problems:
            return WriterOutput(outgoing, stakes)
        if attempt < 2:
            rewritten = writer.write(replace(request, rewrite_text=text, rewrite_problems=problems))
            if rewritten is None:
                unavailable = True
            elif rewritten.text.strip():
                text = rewritten.text.strip()
                stakes = max(stakes, rewritten.stakes, key=_STAKES.index)

    if not networks.RULES[platform].caption_links:
        original = networks.CAPTION_LINK.sub("", original).strip()
    room = len(emoji.fit(original, platform, platform_limit(platform)))
    ends = [match.end() for match in _SENTENCE_END.finditer(original)
            if match.end() <= room and match.end() < len(original)]
    if len(original) <= room:
        ends.append(len(original))
    for end in reversed(ends):
        outgoing = with_link(original[:end].strip())
        if (not _format_problems(outgoing, platform, media, title)
                and not review_content(outgoing, request.voice, (source,))):
            return WriterOutput(outgoing, stakes)
    if unavailable:
        return None
    media_problems = networks.media_problems(platform, with_link(original), media, title)
    return media_problems[0] if media_problems else f"Media couldn’t fit the draft for {networks.RULES[platform].name}."


def _omit(store: MediaStore, draft_id: str, account: Account, row: sqlite3.Row, topic_suggestion_id: str | None,
          reason: str, now: datetime) -> None:
    store.conn.execute(
        "INSERT INTO media_draft_omissions (id, account_id, source_item_id, fetched_at, topic_suggestion_id, reason, day) "
        "VALUES (?, ?, ?, ?, ?, ?, ?) ON CONFLICT(id) DO UPDATE SET account_id = excluded.account_id, "
        "source_item_id = excluded.source_item_id, fetched_at = excluded.fetched_at, "
        "topic_suggestion_id = excluded.topic_suggestion_id, reason = excluded.reason, day = excluded.day",
        (draft_id, account.id, row["id"], row["fetched_at"], topic_suggestion_id, reason, now.date().isoformat()),
    )


def write_drafts(store: MediaStore, *, items: list[SourceItem] | None = None, accounts: list[Account],
                 voice: Voice, writer: DraftWriter, clock: Clock, topic_id: str | None = None,
                 topic_terms: frozenset[str] = frozenset(), topic_kind: str | None = None,
                 topic_suggestion_id: str | None = None,
                 on_first_draft: Callable[[], None] | None = None) -> list[Draft]:
    """Draft from the requested items or all stored items when ``items`` is omitted.

    Reading stored items lets a pass resume after collection and reconsider
    source rules when an embargo ends. Existing drafts keep their revisions.
    """
    if not store.switched_on() or not accounts or items == [] or not store.exists():
        return []
    if items is None:
        rows = store.conn.execute(
            _SOURCE_ITEMS + " ORDER BY COALESCE(i.published_at, i.fetched_at) DESC, i.rowid"
        ).fetchall()
    else:
        rows = [store.conn.execute(_SOURCE_ITEMS + " AND i.source_id = ? AND i.external_id = ?",
                                   (item.source_id, item.external_id)).fetchone() for item in items]
    now = clock.now()
    events = _events(store)
    written = []
    for row in rows:
        if row is None:
            continue
        source = _evidence(row, events, now)
        quote = source.quotable()
        if topic_id is not None and (quote is None or quote.visibility is not Visibility.PUBLIC
                                     or source.decision.outcome is not rules.Outcome.QUOTE):
            continue
        focus = None
        if topic_id is not None and quote is not None:
            passages = (quote.title, *_CLAIM_BREAK.split(quote.text[:2000]))
            focus = max(passages, key=lambda passage: len(topic_terms & set(re.findall(r"[^\W_]+", _normalize(passage)))))
        for account in accounts:
            if account.paused:
                continue
            snapshot = (source.id, row["fetched_at"], source.item.title, source.item.text)
            draft_id = (topic_draft_id(account.platform, topic_id) if topic_id is not None else
                        content_hash(json.dumps((account.id, snapshot, DraftKind.POST.value))))
            if store.conn.execute(
                "SELECT 1 FROM media_drafts WHERE id = ? UNION ALL SELECT 1 FROM media_draft_omissions "
                "WHERE id = ? AND account_id = ? AND source_item_id = ? AND fetched_at = ?",
                (draft_id, draft_id, account.id, source.id, row["fetched_at"]),
            ).fetchone():
                continue
            platform = account.platform
            network = networks.RULES[platform]
            media = _source_media(row) if network.need is not networks.MediaNeed.NONE else ()
            title = _title(quote, platform)
            link = quote.link if quote is not None and network.caption_links else None
            # Copy can fix a media problem only when it can include a cleared link.
            media_problems = networks.media_problems(platform, "", media, title)
            can_add_link = (not media and network.need is networks.MediaNeed.LINK_OR_IMAGE
                            and quote is not None and (link or _URL.search(f"{quote.title}\n{quote.text}")))
            if media_problems and not can_add_link:
                if quote is not None:
                    _omit(store, draft_id, account, row, topic_suggestion_id, media_problems[0], now)
                continue
            # leave the writer room for the story's link, unless the address would take most of the post
            room = network.max_chars - (_length("\n\n" + link, platform) if link else 0)
            # where the link cannot be opened the writer is not given it either, or it writes it into the words
            given = quote if quote is None or link else replace(quote, link=None)
            request = WriterInput(
                account, DraftKind.POST, voice, (given,) if given is not None else (),
                (), room if room > network.max_chars // 2 else network.max_chars, focus,
            )
            output = writer.write(request)
            if output is None or not output.text.strip():
                continue
            fitted = _fit_post(writer, request, output, link, media, title, source)
            if not store.switched_on():
                return written
            if fitted is None:
                continue
            if isinstance(fitted, str):
                if quote is not None:
                    _omit(store, draft_id, account, row, topic_suggestion_id, fitted, now)
                continue
            text = fitted.text
            problems = tuple(review_content(text, voice, (source,)))
            restricted = (source.item.visibility is Visibility.PRIVATE
                          or source.decision.outcome is rules.Outcome.ASK
                          or _RISK.search(output.text) or _RISK.search(text))
            baseline = Stakes.HIGH if restricted else Stakes.MEDIUM if source.item.kind == "release" else Stakes.LOW
            stakes = max(baseline, fitted.stakes, key=_STAKES.index)
            draft = Draft(
                id=draft_id, account_id=account.id, platform=account.platform, kind=DraftKind.POST,
                text=text, source_item_ids=(source.id,), stakes=stakes, reasons=problems,
                state=DraftState.EMBARGOED if problems else DraftState.AWAITING_APPROVAL,
                created_at=now, media=media, title=title,
            )
            inserted = store.conn.execute(
                "INSERT INTO media_drafts (id, account_id, platform, kind, text, source_item_ids_json, "
                "stakes, state, revision, content_hash, reasons_json, created_at, updated_at, media_json, title, "
                "topic_kind, topic_suggestion_id) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) ON CONFLICT(id) DO NOTHING",
                (draft.id, draft.account_id, draft.platform.value, draft.kind.value, draft.text,
                 json.dumps(draft.source_item_ids), draft.stakes.value, draft.state.value,
                 draft.revision, content_hash(draft.text), json.dumps(draft.reasons),
                 now.isoformat(), now.isoformat(), _media_json(media), title, topic_kind, topic_suggestion_id),
            )
            if inserted.rowcount:
                written.append(draft)
                if len(written) == 1 and on_first_draft is not None:
                    on_first_draft()
    return written


def source_post(store: MediaStore, source_id: str, platform: Platform, *, voice: Voice, writer: DraftWriter,
                clock: Clock, item_id: str | None = None) -> WriterOutput | str | None:
    """A first version from the newest item of a source that its rule allows, for the editor; nothing is stored.
    Returns the post, why there is none, or None if the model did not answer."""
    rows = store.conn.execute(
        _SOURCE_ITEMS + " AND i.source_id = ? AND (? IS NULL OR i.id = ?) "
        "ORDER BY COALESCE(i.published_at, i.fetched_at) DESC, i.rowid",
        (source_id, item_id, item_id),
    ).fetchall()
    if item_id is not None and not rows:
        return "This source item is unavailable."
    events, now = _events(store), clock.now()
    for row in rows:
        source = _evidence(row, events, now)
        quote = source.quotable()
        # "Ask me each time" needs the approval a stored draft gets, which bare editor text cannot carry
        if quote is None or not source.can_quote():
            continue
        network = networks.RULES[platform]
        link = quote.link if network.caption_links else None
        room = network.max_chars - (_length("\n\n" + link, platform) if link else 0)
        given = quote if link else replace(quote, link=None)
        request = WriterInput(Account("", platform, ""), DraftKind.POST, voice, (given,), (),
                              room if room > network.max_chars // 2 else network.max_chars)
        output = writer.write(request)
        if output is None or not output.text.strip():
            return None
        fitted = _fit_post(writer, request, output, link, _source_media(row), _title(quote, platform), source)
        if not isinstance(fitted, WriterOutput):
            return fitted
        if source_evidence(store, (source.id,), clock.now()) != (source,):
            return "The source changed while Encore was drafting. Try again."
        problems = review_content(fitted.text, voice, (source,))
        return problems[0] if problems else replace(fitted, source_rules=((source.id, source.rule_json),))
    return "This source has nothing Encore may quote without asking you first."


def topic_draft_id(platform: Platform, topic_id: str) -> str:
    return content_hash(json.dumps((platform.value, topic_id, "topic")))


def _title(quote: SourceItem | None, platform: Platform) -> str | None:
    """A title for networks that have one: the story's own title, cut to fit."""
    limit = networks.RULES[platform].title_max
    if not limit or quote is None or not quote.title.strip():
        return None
    # a cut between graphemes, never inside an emoji; UTF-16 units are at least the characters the title limit counts
    return emoji.fit(" ".join(quote.title.split()), Platform.LINKEDIN, limit)


def _source_media(row: sqlite3.Row) -> tuple[Media, ...]:
    """Media stored with a source item. Connectors do not keep images yet, so
    this is empty until they do."""
    return ()


def _media_json(media: tuple[Media, ...]) -> str:
    return json.dumps([[m.kind.value, m.url, m.width, m.height, m.seconds, *([m.alt] if m.alt else [])] for m in media])


def media_from_json(raw: str | None) -> tuple[Media, ...]:
    try:
        found = tuple(Media(MediaKind(k), url, int(w), int(h), float(s), str(alt[0]) if alt else "")
                      for k, url, w, h, s, *alt in json.loads(raw or "[]"))
        return found if all(math.isfinite(m.seconds) for m in found) else ()
    except (ValueError, TypeError, OverflowError):
        return ()


def content_hash(text: str) -> str:
    """The hash an approval is bound to: an edit makes a new revision and hash."""
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def record_approval(store: MediaStore, draft_id: str, revision: int, text: str, *,
                    released_rule: tuple[str, str] | None = None) -> None:
    """Save the identity and exact text hash of this approval in the caller's transaction."""
    from uuid import uuid4

    store.conn.execute(
        "INSERT INTO media_post_approvals (id, draft_id, revision, text_sha256, released_rule_json) VALUES (?, ?, ?, ?, ?)",
        (uuid4().hex, draft_id, revision, content_hash(text), json.dumps(released_rule) if released_rule else None),
    )


def from_row(row: sqlite3.Row) -> Draft:
    return Draft(
        id=row["id"], account_id=row["account_id"], platform=Platform(row["platform"]),
        kind=DraftKind(row["kind"]), text=row["text"],
        source_item_ids=tuple(json.loads(row["source_item_ids_json"])),
        stakes=Stakes(row["stakes"]), state=DraftState(row["state"]), revision=row["revision"],
        reasons=tuple(json.loads(row["reasons_json"])), target=row["target"],
        created_at=datetime.fromisoformat(row["created_at"]), batch_id=row["batch_id"], warm=bool(row["warm"]),
        media=media_from_json(row["media_json"]), title=row["title"], privacy=row["privacy"],
        own=row["person_hash"] == row["content_hash"],
    )


def list_drafts(store: MediaStore, *, state: str | None = None) -> list[Draft]:
    if not store.switched_on() or not store.exists():
        return []
    query = "SELECT * FROM media_drafts"
    params = ()
    if state is not None:
        query += " WHERE state = ?"
        params = (state,)
    return [from_row(row) for row in store.conn.execute(query + " ORDER BY created_at, id", params)]
