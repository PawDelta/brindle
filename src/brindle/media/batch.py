"""The daily batch: once a day, the drafts awaiting approval go into the
person's normal Inbox as one item under the Media filter. Inside it they are
grouped by story, with Approve, Edit and Skip for each platform's draft.

Media never writes Dev's database. The Inbox reads Media's items through
``inbox_items``, which ``service/inbox.py`` projects alongside Dev's items
with ``product == "media"`` for the filter.

An approval is bound to a draft's exact revision; an edit makes a new revision
that needs approval, and a skip ends the draft.
"""

from __future__ import annotations

import json
from collections import defaultdict
from dataclasses import dataclass
from datetime import date, datetime

from brindle.media import drafts, files, networks, rules, settings, voice
from brindle.media.clock import Clock, SystemClock
from brindle.media.store import MediaStore
from brindle.media.types import Draft, DraftKind, DraftState, Platform, Stakes, Visibility

PRODUCT = "media"     # the Inbox filter Media's items appear under


@dataclass(frozen=True)
class BatchGroup:
    story_id: str
    title: str
    drafts: tuple[Draft, ...]

    @property
    def draft_ids(self) -> tuple[str, ...]:
        return tuple(draft.id for draft in self.drafts)


@dataclass(frozen=True)
class Batch:
    id: str
    day: date
    groups: tuple[BatchGroup, ...]

    @property
    def count(self) -> int:
        return sum(len(g.draft_ids) for g in self.groups)


@dataclass(frozen=True)
class MediaInboxItem:
    """One row in the shared Inbox."""

    id: str
    product: str          # always PRODUCT
    batch_id: str
    title: str            # plain words, e.g. "8 drafts for today"
    count: int
    day: date
    groups: tuple[BatchGroup, ...]


class DraftConflict(ValueError):
    """The action could not be applied to the draft as shown."""


def only_media_problems(draft: Draft, problems: tuple[str, ...]) -> bool:
    """Whether everything wrong with the draft is its picture, video or title, which the person can put right."""
    return bool(problems) and set(problems) <= set(networks.media_problems(draft.platform, draft.text, draft.media, draft.title))


def story_key(store: MediaStore, draft_id: str, source_id: str) -> str:
    row = store.conn.execute("SELECT topic_suggestion_id FROM media_drafts WHERE id = ?", (draft_id,)).fetchone()
    return f"{source_id}:topic:{row[0]}" if row is not None and row[0] else source_id


def _groups(store: MediaStore, waiting: list[Draft], now: datetime, *, repairable: bool = False) -> tuple[BatchGroup, ...]:
    """The waiting drafts that pass review, by story. With ``repairable`` a draft whose only problems are a missing or
    wrong picture, video or title is kept too: the person can put that right where they review it, and approval checks
    it again."""
    current_voice = voice.load(store)
    stories: dict[str, list[Draft]] = defaultdict(list)
    titles = {}
    for draft in waiting:
        evidence = drafts.draft_evidence(store, draft, now)
        problems = drafts.review(draft.text, draft.platform, current_voice, evidence, media=draft.media, title=draft.title,
                                 own=draft.own)
        if problems and not (repairable and only_media_problems(draft, problems)):
            continue
        story = evidence[0]
        source = story.quotable()
        # A draft made from an accepted topic is its own story: the runner's ordinary draft for the same source
        # and network is a different post, and the two must not share an editor.
        key = story_key(store, draft.id, story.id)
        titles[key] = (source.title[:160] if source else "") or "Story"
        stories[key].append(draft)
    return tuple(BatchGroup(key, titles[key], tuple(group)) for key, group in stories.items())


def build_daily_batch(store: MediaStore, clock: Clock) -> Batch | None:
    """Gather today's (in the clock's day) drafts awaiting approval and not yet
    in a batch into today's batch. One batch a day: a second call the same day
    adds new drafts to it rather than making another. None when nothing waits."""
    if not store.switched_on() or not store.exists():
        return None
    now = clock.now()
    day = now.date()
    batch_id = day.isoformat()
    conn = store.conn
    conn.execute("BEGIN IMMEDIATE")
    with conn:
        row = conn.execute("SELECT id FROM media_batches WHERE day = ?", (day.isoformat(),)).fetchone()
        if row is not None:
            batch_id = row["id"]
        pending = [
            draft for draft in drafts.list_drafts(store)
            if draft.state in (DraftState.AWAITING_APPROVAL, DraftState.EMBARGOED)
            and draft.batch_id in (None, batch_id)
        ]
        groups = _groups(store, pending, now)
        if not groups:
            return None
        if row is None:
            conn.execute("INSERT INTO media_batches (id, day, created_at) VALUES (?, ?, ?)",
                         (batch_id, day.isoformat(), now.isoformat()))
        for group in groups:
            for draft in group.drafts:
                if draft.batch_id is None:
                    conn.execute(
                        "UPDATE media_drafts SET batch_id = ?, state = ?, "
                        "reasons_json = '[]', updated_at = ? WHERE id = ?",
                        (batch_id, DraftState.AWAITING_APPROVAL.value, now.isoformat(), draft.id),
                    )
                    draft.batch_id = batch_id
                    draft.state = DraftState.AWAITING_APPROVAL
                    draft.reasons = ()
    return Batch(batch_id, day, groups)


def _waiting_by_batch(store: MediaStore) -> dict[str, list[Draft]]:
    waiting: dict[str, list[Draft]] = defaultdict(list)
    for draft in drafts.list_drafts(store, state=DraftState.AWAITING_APPROVAL.value):
        if draft.batch_id is not None:
            waiting[draft.batch_id].append(draft)
    return waiting


def inbox_items(store: MediaStore, clock: Clock | None = None) -> list[MediaInboxItem]:
    """The Media items for the Inbox: one per batch with drafts still waiting.
    Empty (and the store untouched) while Media is off."""
    if not store.switched_on() or not store.exists():
        return []
    waiting = _waiting_by_batch(store)
    if not waiting:
        return []
    now = (clock or SystemClock()).now()
    items = []
    for row in store.conn.execute("SELECT id, day FROM media_batches ORDER BY day DESC"):
        groups = _groups(store, waiting.get(row["id"], []), now)
        day = date.fromisoformat(row["day"])
        batch = Batch(row["id"], day, groups)
        if batch.count:
            noun = "draft" if batch.count == 1 else "drafts"
            items.append(MediaInboxItem(batch.id, PRODUCT, batch.id,
                                        f"{batch.count} Media {noun}", batch.count, day, groups))
    return items


def _waiting_draft(store: MediaStore, draft_id: str, revision: int | None,
                   batch_id: str | None) -> Draft:
    if store.switched_on() and store.exists():
        row = store.conn.execute("SELECT * FROM media_drafts WHERE id = ?", (draft_id,)).fetchone()
        if row is not None:
            draft = drafts.from_row(row)
            if (draft.state is DraftState.AWAITING_APPROVAL
                    and (revision is None or draft.revision == revision)
                    and (batch_id is None or draft.batch_id == batch_id)):
                return draft
    raise DraftConflict("This draft has changed. Open the latest version in the Inbox.")


def draft_plan(store: MediaStore, draft_id: str) -> dict:
    """What Change kept for a draft: when it goes, and whether it is switched off."""
    row = store.conn.execute("SELECT plan_json FROM media_drafts WHERE id = ?", (draft_id,)).fetchone()
    return json.loads(row["plan_json"]) if row and row["plan_json"] else {}


def _transition(store: MediaStore, draft: Draft, state: DraftState, now: datetime) -> None:
    # every way of approving goes through here, so a version switched off in Change cannot be let out by any of them
    if state in (DraftState.APPROVED, DraftState.YOU_SEND) and draft_plan(store, draft.id).get("off"):
        raise DraftConflict("This network is switched off for this post.")
    if state is DraftState.APPROVED and draft.media:
        from brindle.media import queue

        local = queue.local_only(store.conn, draft)
        hosted = settings.load(store).hosted_posting and not local
        problems = files.refusal(draft.platform, draft.media, hosted=hosted, from_source=local)
        if problems:
            raise DraftConflict(" ".join(problems))
    result = store.conn.execute(
        "UPDATE media_drafts SET state = ?, updated_at = ? WHERE id = ? AND revision = ? "
        "AND state = ? AND content_hash = ?",
        (state.value, now.isoformat(), draft.id, draft.revision,
         draft.state.value, drafts.content_hash(draft.text)),
    )
    if not result.rowcount:
        raise DraftConflict("This draft has changed. Open the latest version in the Inbox.")
    if state in (DraftState.APPROVED, DraftState.YOU_SEND):
        drafts.record_approval(store, draft.id, draft.revision, draft.text)


def approve(store: MediaStore, draft_id: str, revision: int, clock: Clock, *,
            batch_id: str | None = None, privacy: str | None = None) -> None:
    """Approve exactly this revision; a stale revision is refused. ``privacy`` is the
    TikTok audience chosen for this revision (checked against the creator's options at send)."""
    if not store.switched_on() or not store.exists():
        raise DraftConflict("This Media draft is unavailable.")
    now = clock.now()
    conn = store.conn
    conn.execute("BEGIN IMMEDIATE")
    with conn:
        draft = _waiting_draft(store, draft_id, revision, batch_id)
        evidence = drafts.draft_evidence(store, draft, now)
        problems = drafts.review(draft.text, draft.platform, voice.load(store), evidence, media=draft.media, title=draft.title,
                                 own=draft.own)
        if problems:
            raise DraftConflict(" ".join(problems))
        if privacy is not None:
            if draft.platform is not Platform.TIKTOK or privacy not in networks.TIKTOK_PRIVACY_LEVELS:
                raise DraftConflict("That audience is not available for this draft.")
            store.conn.execute("UPDATE media_drafts SET privacy = ? WHERE id = ? AND revision = ?",
                               (privacy, draft.id, draft.revision))
        state = DraftState.YOU_SEND if draft.kind in (DraftKind.REPLY, DraftKind.DM) else DraftState.APPROVED
        _transition(store, draft, state, now)
        if state is DraftState.APPROVED and settings.load(store).hosted_posting:
            from brindle.media import queue

            queue.enqueue(store, draft.id, now)


def approve_all_similar(store: MediaStore, batch_id: str, account_id: str, kind: DraftKind,
                        revisions: dict[str, int], clock: Clock) -> list[str]:
    """Approve the shown, LOW-stakes drafts of one account and kind, each at the
    revision the person saw. Returns the ids approved."""
    approved = []
    now = clock.now()
    for draft_id, revision in revisions.items():
        try:
            draft = _waiting_draft(store, draft_id, revision, batch_id)
            if (draft.account_id != account_id or draft.kind is not kind
                    or draft.stakes is not Stakes.LOW):
                continue
            evidence = drafts.draft_evidence(store, draft, now)
            if any(source.item.visibility is Visibility.PRIVATE
                   or source.decision.outcome is rules.Outcome.ASK for source in evidence):
                continue
            approve(store, draft_id, revision, clock, batch_id=batch_id)
        except DraftConflict:
            continue
        approved.append(draft_id)
    return approved


def skip(store: MediaStore, draft_id: str, clock: Clock, *,
         revision: int | None = None, batch_id: str | None = None) -> None:
    draft = _waiting_draft(store, draft_id, revision, batch_id)
    _transition(store, draft, DraftState.SKIPPED, clock.now())


def edit(store: MediaStore, draft_id: str, text: str, clock: Clock, *,
         revision: int | None = None, batch_id: str | None = None) -> int:
    """Store the person's text as a new revision and return its number."""
    if not store.switched_on() or not store.exists():
        raise DraftConflict("This Media draft is unavailable.")
    now = clock.now()
    conn = store.conn
    conn.execute("BEGIN IMMEDIATE")
    with conn:
        draft = _waiting_draft(store, draft_id, revision, batch_id)
        return edit_revision(store, draft, text, clock, now)


def edit_revision(store: MediaStore, draft: Draft, text: str, clock: Clock, now: datetime) -> int:
    """Validate and edit a draft already selected by the caller's write transaction."""
    evidence = drafts.draft_evidence(store, draft, now)
    current_voice = voice.load(store)
    # the words are checked here; the picture and title are repaired separately, and checked again at approval
    mediawise = set(networks.media_problems(draft.platform, text, draft.media, draft.title))
    problems = [p for p in drafts.review(text, draft.platform, current_voice, evidence, media=draft.media, title=draft.title,
                                         own=draft.own or text != draft.text)
                if p not in mediawise]
    if problems:
        raise DraftConflict(" ".join(problems))
    if draft.text == text:
        return draft.revision
    changed = store.conn.execute(
        "UPDATE media_drafts SET text = ?, revision = revision + 1, content_hash = ?, person_hash = ?, "
        "updated_at = ? WHERE id = ? AND revision = ? AND state = ? AND content_hash = ?",
        (text, drafts.content_hash(text), drafts.content_hash(text), now.isoformat(), draft.id, draft.revision,
         draft.state.value, drafts.content_hash(draft.text)),
    )
    if not changed.rowcount:
        raise DraftConflict("This draft has changed. Open the latest version in the Inbox.")
    if all(source.item.visibility is Visibility.PUBLIC for source in evidence) and not drafts.review(
        draft.text, draft.platform, current_voice, evidence, media=draft.media, title=draft.title, own=draft.own
    ):
        voice.learn_from_edit(store, draft.text, text, clock)
    return draft.revision + 1
