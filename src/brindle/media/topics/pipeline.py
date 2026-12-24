"""Local discovery and explicitly requested drafting from a ranked topic."""

import json
from collections.abc import Iterator
from dataclasses import asdict, replace
from datetime import datetime, timedelta
from random import Random
from uuid import uuid4
from zoneinfo import ZoneInfoNotFoundError

from brindle.media import batch, drafts, learner, networks, queue, voice
from brindle.media.clock import Clock
from brindle.media.sources import iso_time, utc
from brindle.media.store import MediaStore
from brindle.media.topics.ranking import (
    CompanyContext, TopicOption, _terms, active_shortlist_batch, rank_topics, save_shortlist,
)
from brindle.media.topics.sources import (
    LOCAL_TEAM_ID, BlueskyTopics, GDELTTopics, HackerNewsTopics, Topic, TopicHttpGet, TopicKind, TopicSignal,
    TopicSource, WikipediaTopics, XTrendsTopics, company_evidence, discover_topics,
)
from brindle.media.topics.storage import refresh_topics
from brindle.media.types import Account, Draft, DraftKind, Platform
from brindle.service.errors import ServiceError


def _evidence_for(topic: Topic, evidence: dict[str, tuple[TopicSignal, drafts.Evidence]]) -> drafts.Evidence | None:
    for signal in topic.signals:
        if signal.source_item_id and signal.source_item_id in evidence:
            return evidence[signal.source_item_id][1]
    terms = _terms((topic.title, *topic.tags))
    best, overlap = None, 0
    for seed, source in sorted(evidence.values(), key=lambda value: value[0].external_id):
        quote = source.quotable()
        if quote is not None:
            matches = len(terms & _terms((seed.title, quote.text[:2000])))
            if matches > overlap:
                best, overlap = source, matches
    return best


def _posting_slot(store: MediaStore, account: Account, now: datetime) -> datetime | None:
    draft = Draft("", account.id, account.platform, DraftKind.POST, "")
    try:
        current, zone = queue._account(store.conn, draft)
    except (ValueError, ZoneInfoNotFoundError):
        return None
    if current.paused:
        return None
    local_now = now.astimezone(zone) if zone else now
    due = queue._next_slot(store.conn, draft, queue.PILOT[account.platform], local_now, reserve=True)
    return due.astimezone(local_now.tzinfo) if due else None


def _options(topic: Topic, source: drafts.Evidence | None, placements: list[tuple[datetime, Account]],
             current_voice: voice.Voice) -> Iterator[TopicOption]:
    quote = source.quotable() if source else None
    if quote is None:
        return
    expirations = [signal.expires_at for signal in topic.signals
                   if topic.kind is TopicKind.EVERGREEN or signal.source_item_id is None]
    expires = None if None in expirations else max((date for date in expirations if date is not None),
                                                   default=topic.expires_at)
    for slot, account in placements:
        if expires is not None and slot >= expires:
            continue
        tone = current_voice.platform_tone.get(account.platform, current_voice.tone) or None
        link_required = networks.rules_for(account.platform).need is networks.MediaNeed.LINK_OR_IMAGE
        candidate_groups = [(quote.link,)]
        if not link_required:
            candidate_groups.insert(0, (quote.title, *drafts._CLAIM_BREAK.split(quote.text)))
        for candidates in candidate_groups:
            for text in candidates:
                if text and not drafts.review(text, account.platform, current_voice, (source,)):
                    yield TopicOption(topic, learner.extract_choices(
                        topic_kind=topic.kind, platform=account.platform, posted_at=slot, text=text, tone=tone,
                    ))
                    break


def refresh_shortlist(store: MediaStore, accounts: list[Account], current_voice: voice.Voice, *,
                      clock: Clock, http_get: TopicHttpGet | None, rng: Random | None = None) -> None:
    if not store.switched_on():
        return
    now = utc(clock.now())
    last_request = iso_time(store.read_setting("topic_sources_checked_at"))
    sources: list[TopicSource] = []
    if accounts and http_get is not None and (last_request is None or not timedelta() <= now - last_request < timedelta(hours=1)):
        sources = [HackerNewsTopics(), GDELTTopics(), BlueskyTopics(), WikipediaTopics(), XTrendsTopics(store)]
    if http_get is None:
        topics = refresh_topics(store, LOCAL_TEAM_ID, [], now)
    else:
        topics = discover_topics(store, LOCAL_TEAM_ID, sources=sources, http_get=http_get, clock=clock)
    if not store.switched_on():
        return
    if sources:
        store.write_setting("topic_sources_checked_at", now.isoformat())
    previous_batch = active_shortlist_batch(store, LOCAL_TEAM_ID)
    if not accounts or not topics:
        if previous_batch:
            save_shortlist(store, LOCAL_TEAM_ID, uuid4().hex, [])
        return
    evidence = company_evidence(store, now)
    source_terms = []
    for signal, source in evidence.values():
        quote = source.quotable()
        if quote is not None:
            source_terms.extend((signal.title, quote.text[:2000]))
    recent = tuple(row["text"] for row in store.conn.execute(
        """SELECT coalesce(q.text, d.text) AS text FROM media_deliveries q JOIN media_drafts d ON d.id = q.draft_id
            WHERE q.kind IN ('post', 'thread') AND q.state = 'sent' AND q.dry_run = 0 AND q.sent_at >= ?
            ORDER BY q.sent_at DESC LIMIT 50""", ((now - timedelta(days=30)).isoformat(),),
    ))
    company = CompanyContext(industry_terms=(current_voice.audience,), source_terms=tuple(source_terms),
                             voice_terms=(current_voice.tone, *current_voice.platform_tone.values()), past_post_terms=recent)
    placements = _placements(store, accounts, now, include_later=True)
    decided = {row["topic_id"] for row in store.conn.execute(
        "SELECT topic_id FROM media_topic_suggestions WHERE team_id = ? AND decision IS NOT NULL", (LOCAL_TEAM_ID,),
    )}
    options = []
    for topic in topics:
        if topic.id in decided:
            continue
        best = max(
            _options(topic, _evidence_for(topic, evidence), placements, current_voice),
            key=lambda option: learner.score_choices(store, LOCAL_TEAM_ID, option.choices),
            default=None,
        )
        if best is not None:
            options.append(best)
    ranked = rank_topics(store, LOCAL_TEAM_ID, options, company=company, clock=clock, rng=rng)
    # The same ordered topics and posting choices keep their existing suggestion IDs.
    signature = [(item.option.topic.id, json.dumps(asdict(item.option.choices))) for item in ranked]
    previous = store.conn.execute(
        "SELECT topic_id, choices_json FROM media_topic_suggestions WHERE team_id = ? AND batch_id = ? ORDER BY position",
        (LOCAL_TEAM_ID, previous_batch),
    )
    if previous_batch is None or signature != [tuple(row) for row in previous]:
        save_shortlist(store, LOCAL_TEAM_ID, uuid4().hex, [replace(item, id=uuid4().hex) for item in ranked])


def _placements(store: MediaStore, accounts: list[Account], now: datetime, *,
                include_later: bool = False) -> list[tuple[datetime, Account]]:
    slots = []
    for account in accounts:
        if networks.rules_for(account.platform).need is networks.MediaNeed.REQUIRED:
            continue
        due = _posting_slot(store, account, now)
        if due is not None:
            slots.append((due, account))
            if include_later:
                later = _posting_slot(store, account, utc(due) + timedelta(hours=6))
                if later is not None:
                    slots.append((later, account))
    return sorted(slots, key=lambda value: (value[0], value[1].id))


def draft_suggestion(store: MediaStore, suggestion_id: str, *, clock: Clock, writer: drafts.DraftWriter) -> Draft:
    """Prepare a draft for an accepted suggestion using current company evidence."""
    now = utc(clock.now())
    topics = refresh_topics(store, LOCAL_TEAM_ID, [], now, observe_company=False)
    row = store.conn.execute(
        "SELECT topic_id, choices_json FROM media_topic_suggestions WHERE team_id = ? AND id = ? AND decision = 'accepted'",
        (LOCAL_TEAM_ID, suggestion_id),
    ).fetchone()
    topic = next((topic for topic in topics if row is not None and topic.id == row["topic_id"]), None)
    if row is None or topic is None:
        raise ServiceError("not_found", "No active accepted topic suggestion", 404)
    try:
        platform = Platform(json.loads(row["choices_json"])["platform"])
    except (KeyError, TypeError, ValueError):
        raise ServiceError("conflict", "The topic needs a valid posting choice", 409) from None
    account_rows = store.conn.execute(
        "SELECT id, handle, dry_run FROM media_accounts WHERE platform = ? AND paused = 0 ORDER BY id",
        (platform.value,),
    )
    accounts = [Account(row["id"], platform, row["handle"], bool(row["dry_run"])) for row in account_rows]
    source = _evidence_for(topic, company_evidence(store, now))
    current_voice = voice.load(store)
    slots = _placements(store, accounts, now)
    if source is None or next(_options(topic, source, slots, current_voice), None) is None:
        raise ServiceError("conflict", "The topic needs a connected account and cleared evidence", 409)
    _, account = slots[0]
    drafts.write_drafts(store, items=[source.item], accounts=[account], voice=current_voice,
                        writer=writer, clock=clock, topic_id=topic.id, topic_kind=topic.kind.value,
                        topic_suggestion_id=suggestion_id,
                        topic_terms=frozenset(_terms((topic.title, *topic.tags))))
    batch.build_daily_batch(store, clock)
    draft_id = drafts.topic_draft_id(platform, topic.id)
    existing = store.conn.execute("SELECT * FROM media_drafts WHERE id = ?", (draft_id,)).fetchone()
    if existing is None:
        omission = store.conn.execute(
            """SELECT o.reason FROM media_draft_omissions o JOIN media_source_items i ON i.id = o.source_item_id
               WHERE o.id = ? AND o.account_id = ? AND o.source_item_id = ? AND o.fetched_at = i.fetched_at""",
            (draft_id, account.id, source.id),
        ).fetchone()
        if omission is not None:
            raise ServiceError("media_target_omitted", omission["reason"], 409)
        raise ServiceError("conflict", "Media could not prepare a draft for this topic", 409)
    return drafts.from_row(existing)
