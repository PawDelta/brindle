"""What the person decides about an email, and how an approval reaches the customer's email tool.

Approving is the one step that talks to the tool, and it is the step that must never happen twice. So it is two short
writes with the call between them: the first moves the draft to ``approved`` (a second Approve, from this window or
another, now finds it decided and does nothing), the call is made with no lock held, and the second records what the
tool answered. A campaign made in the tool is written down the moment it exists, so a failure afterwards never makes a
second one. Nothing is repeated on its own: a failure puts the draft back in review with a plain sentence, except
when it is unknown whether the tool acted (``unconfirmed``), which waits for the person to look in their tool.

A campaign in the tool is bound to exactly what was approved: the key it was made through, the content, the audience
and the sender (``binding``). If any of them changed since (a refusal, then a new audience), the campaign is not
sent: it is deleted if it is still a draft and a new one is made. Before acting on a campaign that already exists, the
tool is asked where it stands, so a campaign that already went out is recorded, never sent twice. ``reconcile`` does
the same later, for an approval left half done by a crash and for a scheduled email that has since been sent.
"""

from __future__ import annotations

import hashlib
import json
import uuid
from datetime import datetime, timedelta

from brindle import airgap
from brindle.media import voice
from brindle.media.batch import DraftConflict
from brindle.media.clock import Clock
from brindle.media.email import accounts, drafting
from brindle.media.email import blocks as blk
from brindle.media.email.model import EmailDraft, content_hash, get, list_drafts
from brindle.media.email.providers.base import (
    CampaignContent, CampaignRef, CampaignStatus, EmailProvider, ProviderError,
)
from brindle.media.store import MediaStore
from brindle.media.types import DraftState

_REVIEWABLE = (DraftState.AWAITING_APPROVAL, DraftState.EMBARGOED)
_DECIDED = (DraftState.APPROVED, DraftState.SCHEDULED, DraftState.SENT)
_ABANDONED_AFTER = timedelta(minutes=15)    # an approval still "sending" after this was left by a crash
_NUMBERS_EVERY = timedelta(hours=6)         # how often a sent email's numbers are read again
_NUMBERS_FOR = timedelta(days=14)           # and for how long after it went out
_STAGE, _DISPATCH = "stage", "dispatch"     # a campaign's stage is "dispatch" once the tool was asked to send it
# Once the tool has been asked to send, nothing here can know that the request is over (it may be on its way in this
# process or another, and a tool's "draft" may only mean it has not caught up), so an email whose outcome is not known
# stays approved and is never sent or replaced from here until the tool itself settles it: it says the email has gone
# out, or that it no longer has the campaign.


def _locked(store: MediaStore, draft_id: str, revision: object) -> EmailDraft:
    draft = get(store, draft_id)
    if draft is None or revision != draft.revision:
        raise DraftConflict("This email has changed. Open the latest version.")
    return draft


def _iso(value: object, what: str) -> str:
    try:
        at = datetime.fromisoformat(value) if isinstance(value, str) else None
    except ValueError:
        at = None
    if at is None or at.tzinfo is None:
        raise DraftConflict(f"{what} needs a date, a time and a time zone.")
    return at.isoformat()


def _plan(store: MediaStore, draft: EmailDraft, body: dict, now: datetime) -> None:
    """When it goes and who it goes to. A new revision, so an approval made from a window that showed the old plan is
    refused."""
    columns: dict[str, object] = {}
    if "at" in body:
        if not body["at"] and (draft.post_id or draft.story_id):
            raise DraftConflict("Choose a time for this email version.")
        current = store.conn.execute("SELECT plan_json FROM media_email_drafts WHERE id = ?", (draft.id,)).fetchone()
        plan = {"at": _iso(body["at"], "The time to send")} if body["at"] else {}
        if json.loads(current["plan_json"] or "{}").get("account_reapproval"):
            plan["account_reapproval"] = True
        columns["plan_json"] = json.dumps(plan) if plan else None
    if "audienceId" in body:
        audience = body["audienceId"]
        if audience is not None and (not isinstance(audience, str) or not audience):
            raise DraftConflict("Choose who this email goes to.")
        columns.update(audience_id=audience, audience_name=str(body.get("audienceName") or "") if audience else None,
                       segment_id=None, segment_name=None)
    if "segmentId" in body:
        segment = body.get("segmentId")
        if segment is not None and not isinstance(segment, str):
            raise DraftConflict("Choose a part of the audience from the list.")
        columns.update(segment_id=segment, segment_name=str(body.get("segmentName") or "") if segment else None)
    if not columns:
        raise DraftConflict("Nothing to change.")
    assigns = ", ".join(f"{name} = ?" for name in columns)
    changed = store.conn.execute(
        f"UPDATE media_email_drafts SET {assigns}, delivery_state = NULL, delivery_note = NULL, "
        "revision = revision + 1, updated_at = ? "
        "WHERE id = ? AND revision = ? AND state IN (?, ?)",
        (*columns.values(), now.isoformat(), draft.id, draft.revision, *(s.value for s in _REVIEWABLE)))
    if not changed.rowcount:
        raise DraftConflict("This email has changed. Open the latest version.")


def _edit(store: MediaStore, draft: EmailDraft, body: dict, now: datetime) -> None:
    subject = " ".join(str(body.get("subject", draft.subject)).split())
    preview = " ".join(str(body.get("previewText", draft.preview_text)).split())
    try:
        blocks = blk.parse_blocks(body["blocks"]) if "blocks" in body else draft.blocks
    except ValueError as error:
        raise DraftConflict(str(error)) from None
    saved = (subject, preview, blocks) != (draft.subject, draft.preview_text, draft.blocks)
    own_body = draft.own or blocks != draft.blocks
    found = drafting.problems(subject, preview, blocks, voice.load(store),
                              drafting.draft_evidence(store, draft, now), own=own_body)
    if found:
        raise DraftConflict(" ".join(found))
    if not saved:
        return
    digest = content_hash(subject, preview, blocks)
    changed = store.conn.execute(
        "UPDATE media_email_drafts SET subject = ?, preview_text = ?, blocks_json = ?, content_hash = ?, "
        "person_hash = ?, state = ?, reasons_json = '[]', delivery_state = NULL, delivery_note = NULL, "
        "revision = revision + 1, updated_at = ? "
        "WHERE id = ? AND revision = ? AND state IN (?, ?)",
        (subject, preview, json.dumps([b.to_json() for b in blocks]), digest, digest if own_body else None,
         DraftState.AWAITING_APPROVAL.value, now.isoformat(), draft.id, draft.revision,
         *(s.value for s in _REVIEWABLE)))
    if not changed.rowcount:
        raise DraftConflict("This email has changed. Open the latest version.")


def _approval_target(store: MediaStore, draft: EmailDraft, now: datetime,
                     expected_live: bool | None = None) -> tuple[EmailProvider, dict, str]:
    if draft.state is DraftState.EMBARGOED:
        raise DraftConflict(" ".join(draft.reasons) or "This email is held back.")
    if drafting.post_changed(store, draft):
        raise DraftConflict("The post changed after Media wrote its email. Skip the email and add it again to use the new words.")
    found = accounts.provider_for(store, draft.account_id, live=True)
    if found is None or found[1]["paused"]:
        raise DraftConflict("Connect your email tool before approving.")
    row = found[1]
    if expected_live is not None and expected_live != (not row["dry_run"]):
        raise DraftConflict("The email account's sending mode changed. Open the latest draft and approve it again.")
    audience = draft.audience_id or row["audience_id"]
    if not audience:
        raise DraftConflict("Choose who this email goes to.")
    sender = accounts.sender_of(row)
    if not sender.complete():
        raise DraftConflict("Add the name and address your emails come from, in Accounts.")
    if draft.at and not (draft.post_id or draft.story_id):
        # a time the person chose is kept or refused, never swapped for "now"
        if not found[0].capabilities.can_schedule:
            raise DraftConflict(f"{found[0].info.name} cannot send at a chosen time from here. "
                                "Clear the time to send as soon as you approve.")
        if datetime.fromisoformat(draft.at) <= now:
            raise DraftConflict("The time you chose has passed. Choose a new time, or clear it to send right away.")
    problems = drafting.check(store, draft, voice.load(store), now)
    if problems:
        raise DraftConflict(" ".join(problems))
    return found[0], row, audience


def _begin_approval(store: MediaStore, draft: EmailDraft, now: datetime,
                    expected_live: bool | None = None) -> tuple[dict, str, str | None]:
    provider, row, audience = _approval_target(store, draft, now, expected_live)
    if draft.delivery_state == "queued":
        plan = json.loads(store.conn.execute("SELECT plan_json FROM media_email_drafts WHERE id = ?",
                                            (draft.id,)).fetchone()["plan_json"])
        if plan["binding"] != _binding(draft, row, provider, audience, draft.segment_id):
            raise DraftConflict("The sender or audience changed. Check the email and approve it again.")
    # This approval gets its own identity. Everything it writes from here on checks that it still holds it, so an
    # approval that was reopened or replaced while its calls were still on their way can change nothing afterwards.
    draft.attempt = uuid.uuid4().hex
    # What was approved, live or preview included: the send checks the account still matches it.
    plan = {"at": draft.at, "binding": _binding(draft, row, provider, audience, draft.segment_id),
            "connection": provider.connection_id()}
    store.conn.execute(
        "UPDATE media_email_drafts SET state = ?, delivery_state = 'sending', delivery_note = NULL, attempt = ?, "
        "plan_json = ?, updated_at = ? WHERE id = ? AND revision = ? AND state = ?",
        (DraftState.APPROVED.value, draft.attempt, json.dumps(plan), now.isoformat(), draft.id, draft.revision,
         draft.state.value))
    return row, audience, draft.segment_id


def queue_version(store: MediaStore, draft: EmailDraft, now: datetime, *, expected_live: bool | None = None) -> None:
    """Record an approved version within the caller's transaction. The Media pass sends it when due."""
    if draft.state in _DECIDED:
        return
    if draft.state not in _REVIEWABLE or not (draft.post_id or draft.story_id):
        raise DraftConflict("This email is no longer part of this post.")
    if not draft.at or datetime.fromisoformat(draft.at) <= now:
        raise DraftConflict("Choose a future time for the email.")
    if draft.post_id:
        from brindle.media import made_launches

        if made_launches.holds(store.conn, draft.post_id, now):
            raise DraftConflict("This email goes out with its launch. Approve the launch post and it follows.")
    provider, row, audience = _approval_target(store, draft, now, expected_live)
    plan = {"at": draft.at, "binding": _binding(draft, row, provider, audience, draft.segment_id)}
    store.conn.execute(
        "UPDATE media_email_drafts SET state = ?, delivery_state = 'queued', delivery_note = NULL, "
        "due_at = ?, plan_json = ?, updated_at = ? WHERE id = ?",
        (DraftState.SCHEDULED.value, draft.at, json.dumps(plan), now.isoformat(), draft.id))


class _Superseded(Exception):
    """This approval no longer owns the email: it was reopened, or approved again, while its calls were on their way."""


def _write(store: MediaStore, draft: EmailDraft, assignments: str, params: tuple) -> None:
    """A write by the approval that holds ``draft.attempt``. Nothing is written, and ``_Superseded`` is raised, when
    another has taken over since (which also stops it before it can ask the tool to send)."""
    with store.transaction() as conn:
        done = conn.execute(f"UPDATE media_email_drafts SET {assignments} WHERE id = ? AND attempt = ? AND state = ?",
                            (*params, draft.id, draft.attempt, DraftState.APPROVED.value))
    if not done.rowcount:
        raise _Superseded


def _as_approved(store: MediaStore, draft: EmailDraft, segment: str | None) -> tuple[EmailProvider, dict]:
    """The provider and the approved plan, refused unless the email account is still what this approval was for."""
    found = accounts.provider_for(store, draft.account_id, live=True)
    if found is None:
        raise ProviderError("auth", "Connect your email tool first.")
    provider, row = found
    plan = json.loads(store.conn.execute("SELECT plan_json FROM media_email_drafts WHERE id = ?",
                                         (draft.id,)).fetchone()["plan_json"])
    if row["paused"] or plan["binding"] != _binding(draft, row, provider, draft.audience_id or row["audience_id"], segment):
        raise ProviderError("invalid", "The email account changed. Check the email and approve it again.")
    return provider, plan


def _deliver(store: MediaStore, draft: EmailDraft, row: dict, audience: str, segment: str | None,
             clock: Clock) -> None:
    """Make the campaign in the tool and send or schedule it. No lock is held."""
    provider, plan = _as_approved(store, draft, segment)
    now = clock.now()
    at = datetime.fromisoformat(plan["at"]) if plan.get("at") and not (draft.post_id or draft.story_id) else None
    if at is not None and (at <= now or not provider.capabilities.can_schedule):
        # a time that cannot be kept is refused: the email is never sent right away in its place
        raise ProviderError("invalid", "The time you chose cannot be kept. Choose another, or clear it to send "
                                       f"right away. {provider.info.name} was not asked to send anything.")
    binding = _binding(draft, row, provider, audience, segment)
    ref = draft.campaign
    if ref is not None and not provider.owns(ref):
        ref = _leave_other_account(store, draft, provider, ref)
    elif ref is not None and ref.extra.get("binding") != binding:
        ref = _drop_stale(store, draft, provider, ref)
    if ref is not None:
        status = provider.read_status(ref)
        if status is not None and status.state in ("sent", "sending", "scheduled"):
            return _finish_from(store, draft, status, clock.now(), provider.info.name)
        if status is not None and status.state in ("gone", "cancelled") and ref.extra.get(_STAGE) != _DISPATCH:
            ref = _forget(store, draft)     # never asked to send it, and it is not there to be: a new one is made
        elif status is not None and status.state in ("draft", "gone") and ref.extra.get(_STAGE) == _DISPATCH:
            # Asked to send, and the tool shows a draft or no longer has it. Neither says it did not go out: the request
            # may still be on its way, and a campaign that went out can be deleted afterwards.
            raise ProviderError("unconfirmed", f"{provider.info.name} was asked to send this email and has not said "
                                               f"it went out. Look in {provider.info.name} first.")
        elif status is not None and status.state != "draft":
            raise ProviderError("unconfirmed", f"{provider.info.name} does not say where this campaign stands. "
                                               f"Look in {provider.info.name} before sending again.")
    if ref is None:
        ref = _create(store, draft, provider, row, audience, segment, binding, now)
    elif ref.extra.get("content") != "done":
        try:
            ref = _put_content(store, draft, provider, ref, _content(draft, row, provider, audience, now), binding)
        except ProviderError as error:
            if error.code != "stale_draft":
                raise
            _drop_stale(store, draft, provider, ref)
            ref = _create(store, draft, provider, row, audience, segment, binding, now)
    # From here the tool may act. Written down first, so a crash from now on is settled by asking the tool, and one
    # before this point is known to have sent nothing.
    with store.transaction():       # making the campaign takes a while: the account may have changed since
        if not store.switched_on():
            raise ProviderError("blocked", "Media is off. Turn it back on and approve the email again.")
        _as_approved(store, draft, segment)
        # So may the rule of a source that Calendar copy was drafted from.
        evidence = drafting.draft_evidence(store, draft, clock.now())
        if any(source.must_quote for source in evidence) and (
                problems := drafting.check(store, draft, voice.load(store), clock.now())):
            raise ProviderError("blocked", " ".join(problems))
        ref = _set_stage(store, draft, ref, _DISPATCH)
    try:
        delivery = provider.schedule(ref, at) if at is not None else provider.send_now(ref)
    except ProviderError as error:
        if error.code != "unconfirmed":
            _set_stage(store, draft, ref, "made")       # a clear refusal: nothing went out
        raise
    if at is not None and not delivery.dry_run:
        _confirm_scheduled(provider, ref)
    if delivery.ref != ref:
        _remember(store, draft, delivery.ref)
    _finish(store, draft, delivery.status, delivery.at, delivery.dry_run, clock.now(), provider.info.name, asked_at=at)


def _binding(draft: EmailDraft, row: dict, provider: EmailProvider, audience: str | None, segment: str | None) -> str:
    """What a campaign in the tool was made from. A campaign is only ever sent while this is what is approved."""
    sender = accounts.sender_of(row)
    payload = json.dumps([provider.connection_id(), provider.dry_run, draft.account_id,
                          content_hash(draft.subject, draft.preview_text, draft.blocks), audience, segment,
                          [sender.name, sender.email, sender.reply_to]])
    return hashlib.sha256(payload.encode()).hexdigest()[:24]


def _content(draft: EmailDraft, row: dict, provider: EmailProvider, audience: str, now: datetime) -> CampaignContent:
    known = next((a for a in provider.list_audiences() if a.id == audience), None)
    return CampaignContent(
        name=f"{draft.subject} ({now.date().isoformat()})"[:120], subject=draft.subject,
        preview_text=draft.preview_text,
        html=blk.render_html(draft.subject, draft.preview_text, draft.blocks, footer_html=provider.unsubscribe_html),
        text=blk.render_text(draft.blocks, footer_text=provider.unsubscribe_text),
        sender=accounts.sender_of(row, known),
    )


def _create(store: MediaStore, draft: EmailDraft, provider: EmailProvider, row: dict, audience: str,
            segment: str | None, binding: str, now: datetime) -> CampaignRef:
    """Make the empty campaign, write it down, and only then put the content in: a crash or a failure while uploading
    still leaves the campaign on record, to be finished and never made twice."""
    content = _content(draft, row, provider, audience, now)
    try:
        ref = provider.create_campaign(content, audience, segment)
    except ProviderError as error:
        if error.code == "unconfirmed" and error.ref is None:
            # Whether the tool made it is not known. Nothing can have been sent (that needs a campaign on record), so
            # the email goes back to review, and making it again can at worst leave an unsent draft in their tool.
            raise ProviderError("unavailable", f"{provider.info.name} did not confirm that it made this email, so "
                                               "nothing was sent. If you find an unsent draft of it there, you can "
                                               "delete it. Approve again to try once more.") from None
        raise
    ref = _remember(store, draft, _stamp(ref, binding, done=False))
    return _put_content(store, draft, provider, ref, content, binding)


def _put_content(store: MediaStore, draft: EmailDraft, provider: EmailProvider, ref: CampaignRef,
                 content: CampaignContent, binding: str) -> CampaignRef:
    """Put the content into a campaign that is on record, the first time or after a failure. It is the same campaign,
    not a second one."""
    try:
        ref = provider.finish_content(ref, content)
    except ProviderError as error:
        if error.ref is not None:
            _remember(store, draft, _stamp(error.ref, binding, done=False))
        raise
    return _remember(store, draft, _stamp(ref, binding, done=True))


def _stamp(ref: CampaignRef, binding: str, *, done: bool) -> CampaignRef:
    extra = {k: v for k, v in ref.extra.items() if k != "content"}
    return CampaignRef(ref.provider, ref.campaign_id, ref.dry_run,
                       {**extra, "binding": binding, **({"content": "done"} if done else {})})


def _leave_other_account(store: MediaStore, draft: EmailDraft, provider: EmailProvider, ref: CampaignRef) -> None:
    """The campaign was made through another account than the one connected now. Its id means nothing here, so it is
    never read, changed or deleted through this key. Where it was never asked to go out, it is simply left behind (an
    unsent draft in the old account) and a new one is made; where it may have gone out, the approval stops."""
    if ref.extra.get(_STAGE) == _DISPATCH:
        raise ProviderError("unconfirmed", f"This email was approved through a different {provider.info.name} account "
                                           "than the one connected now, so brindle cannot see whether it went out. "
                                           f"Look in that account before sending again.")
    return _forget(store, draft)


def _drop_stale(store: MediaStore, draft: EmailDraft, provider: EmailProvider, ref: CampaignRef) -> None:
    """The campaign in the tool was made for an earlier version of this email. Delete it if it has not gone out, and
    let a new one be made (answers None: the campaign is forgotten). One that already went out, whose state is not
    known, or that the tool was asked to send (so that request may still be on its way), stops the approval instead."""
    status = provider.read_status(ref)
    if status is not None and status.state not in ("draft", "cancelled", "gone") or ref.extra.get(_STAGE) == _DISPATCH:
        raise ProviderError("unconfirmed", f"An earlier version of this email is already in {provider.info.name} "
                                           f"and is not a draft. Look in {provider.info.name} before sending again.")
    try:
        provider.discard(ref)
    except ProviderError:
        pass    # an unsent draft left in their tool is harmless: nothing refers to it any more, so it is never sent
    return _forget(store, draft)


def _forget(store: MediaStore, draft: EmailDraft) -> None:
    _write(store, draft, "campaign_json = NULL", ())
    draft.campaign = None


def _confirm_scheduled(provider: EmailProvider, ref: CampaignRef) -> None:
    """After a schedule request the tool must say it is scheduled (or already out). A campaign it still calls a draft
    was not taken, and Media does not say it was."""
    try:
        status = provider.read_status(ref)
    except ProviderError:
        return      # the request itself was answered with success; the check is a second opinion, not a requirement
    if status is not None and status.state in ("draft", "cancelled"):
        raise ProviderError("unconfirmed", f"{provider.info.name} did not put this email in its schedule. "
                                           f"Open it in {provider.info.name} to see why.")


def _remember(store: MediaStore, draft: EmailDraft, ref: CampaignRef) -> CampaignRef:
    _write(store, draft, "campaign_json = ?", (ref.to_json(),))
    draft.campaign = ref
    return ref


def _set_stage(store: MediaStore, draft: EmailDraft, ref: CampaignRef, stage: str) -> CampaignRef:
    """Write down how far this campaign got: ``dispatch`` once the tool has been asked to send or schedule it, which is
    the only point at which it may have gone out."""
    if ref.dry_run or ref.extra.get(_STAGE) == stage:
        return ref
    return _remember(store, draft, CampaignRef(ref.provider, ref.campaign_id, ref.dry_run, {**ref.extra, _STAGE: stage}))


def _finish_from(store: MediaStore, draft: EmailDraft, status: CampaignStatus, now: datetime, name: str) -> None:
    """The tool already has it as scheduled, going out, or sent: record that, and send nothing. One that is still going
    out stays scheduled until the tool says it has finished."""
    sent = status.state == "sent"
    _finish(store, draft, "sent" if sent else "scheduled", None if sent else status.at or now, False, now, name,
            asked_at=None, sent_at=status.at if sent else None)


def _finish(store: MediaStore, draft: EmailDraft, status: str, at: datetime | None, dry_run: bool, now: datetime,
            name: str, *, asked_at: datetime | None, sent_at: datetime | None = None) -> None:
    state = DraftState.SENT if status == "sent" else DraftState.SCHEDULED
    note = None
    if dry_run:
        note = "Preview only. Nothing was sent. Turn on live sending in Accounts to send for real."
    elif at is not None and asked_at is not None and at != asked_at:
        note = f"{name} sends on the quarter hour, so this goes out a little later than you chose."
    _write(store, draft, "state = ?, delivery_state = ?, delivery_note = ?, due_at = ?, sent_at = ?, updated_at = ?",
           (state.value, "previewed" if dry_run else status, note, at.isoformat() if at else None,
            (sent_at or now).isoformat() if status == "sent" else None, now.isoformat()))


def _fail(store: MediaStore, draft: EmailDraft, error: ProviderError, now: datetime) -> None:
    unknown = error.code == "unconfirmed"
    with store.transaction():
        _write(store, draft, "state = ?, delivery_state = ?, delivery_note = ?, updated_at = ?",
               (DraftState.APPROVED.value if unknown else DraftState.AWAITING_APPROVAL.value,
                "unconfirmed" if unknown else None, error.message, now.isoformat()))
        if not unknown:
            accounts.reset_reopened_draft(store, draft.account_id, draft.id, now)


def _finish_approval(store: MediaStore, draft: EmailDraft, row: dict, audience: str, segment: str | None,
                     clock: Clock) -> None:
    try:
        _deliver(store, draft, row, audience, segment, clock)
    except ProviderError as error:
        try:
            _fail(store, draft, error, clock.now())
        except _Superseded:
            pass
    except _Superseded:
        pass


def skip_version(store: MediaStore, draft: EmailDraft, now: datetime) -> None:
    """Withdraw an editable email version within the caller's write transaction."""
    store.conn.execute(
        "UPDATE media_email_drafts SET state = ?, delivery_state = NULL, delivery_note = NULL, due_at = NULL, "
        "revision = revision + 1, updated_at = ? WHERE id = ? AND revision = ?",
        (DraftState.SKIPPED.value, now.isoformat(), draft.id, draft.revision))


def decide(store: MediaStore, draft_id: str, body: dict, clock: Clock) -> dict:
    if not store.switched_on() or not store.exists():
        raise DraftConflict("This Media draft is unavailable.")
    action, now = body.get("action"), clock.now()
    with store.transaction():
        draft = _locked(store, draft_id, body.get("revision"))
        if action == "approve" and draft.state in _DECIDED:
            return view(store, draft_id, clock)       # a second Approve finds it already on its way
        queued_skip = action == "skip" and draft.state is DraftState.SCHEDULED and draft.delivery_state == "queued"
        if draft.state not in _REVIEWABLE and not queued_skip:
            raise DraftConflict("This email has already been decided.")
        if action == "plan":
            _plan(store, draft, body, now)
        elif action == "edit":
            _edit(store, draft, body, now)
        elif action == "skip":
            skip_version(store, draft, now)
            return view(store, draft_id, clock)
        elif action == "approve":
            expected_live = body.get("expectedLive")
            if "expectedLive" in body and type(expected_live) is not bool:
                raise ValueError("expectedLive must be true or false")
            if draft.post_id or draft.story_id:
                queue_version(store, draft, now, expected_live=expected_live)
                return view(store, draft_id, clock)
            row, audience, segment = _begin_approval(store, draft, now, expected_live)
        else:
            raise ValueError("Unknown review action")
    if action == "approve":
        _finish_approval(store, draft, row, audience, segment, clock)
    return view(store, draft_id, clock)


def view(store: MediaStore, draft_id: str, clock: Clock) -> dict:
    draft = get(store, draft_id)
    if draft is None:
        raise DraftConflict("This email is unavailable.")
    return project(store, draft)


def project(store: MediaStore, draft: EmailDraft) -> dict:
    """One draft as the app draws it: the inbox preview, the body, who it goes to and where it stands."""
    found = accounts.provider_for(store, draft.account_id)
    row = found[1] if found else store.conn.execute(
        "SELECT * FROM media_email_accounts WHERE id = ?", (draft.account_id,)).fetchone()
    row = dict(row) if row else {}
    cls = type(found[0]) if found else None
    return {
        "id": draft.id, "revision": draft.revision, "state": draft.state.value,
        **({"linked": True} if draft.post_id or draft.story_id else {}),
        **({"sourceChanged": True} if draft.state in _REVIEWABLE and drafting.post_changed(store, draft) else {}),
        "accountId": draft.account_id, "provider": row.get("provider", ""),
        "providerName": cls.info.name if cls else row.get("provider", ""),
        "sender": {"name": row.get("sender_name", ""), "email": row.get("sender_email", "")},
        "subject": draft.subject, "previewText": draft.preview_text,
        "blocks": [b.to_json() for b in draft.blocks],
        "audienceId": draft.audience_id or row.get("audience_id"),
        "audienceName": draft.audience_name if draft.audience_id else row.get("audience_name"),
        "segmentId": draft.segment_id, "segmentName": draft.segment_name,
        "canSchedule": bool(draft.post_id or draft.story_id or (cls and cls.capabilities.can_schedule)),
        "segments": bool(cls and cls.capabilities.segments),
        "live": not row.get("dry_run", 1),
        "at": draft.at, "dueAt": draft.due_at, "sentAt": draft.sent_at, "created": draft.created_at,
        "delivery": draft.delivery_state, "note": draft.delivery_note,
        "reasons": list(draft.reasons), "stats": draft.stats,
    }


def _read_numbers(store: MediaStore, clock: Clock, draft: EmailDraft) -> dict | None:
    """Ask the tool how a sent email did, and keep the answer."""
    if draft.state is not DraftState.SENT or draft.campaign is None or draft.campaign.dry_run:
        return draft.stats
    found = accounts.provider_for(store, draft.account_id, live=True)
    if found is None:
        return draft.stats
    try:
        stats = found[0].read_stats(draft.campaign)
    except ProviderError:
        return draft.stats
    if stats is None:
        return draft.stats
    with store.transaction() as conn:
        conn.execute("UPDATE media_email_drafts SET stats_json = ?, stats_at = ? WHERE id = ?",
                     (json.dumps(stats.to_json()), clock.now().isoformat(), draft.id))
    return stats.to_json()


def refresh_stats(store: MediaStore, clock: Clock, draft_id: str) -> dict | None:
    """What the person asked for: where the email stands in the tool, and then its numbers."""
    reconcile_one(store, clock, draft_id)
    draft = get(store, draft_id)
    return _read_numbers(store, clock, draft) if draft else None


def _move(store: MediaStore, draft: EmailDraft, state: DraftState, now: datetime, *, delivery_state: str | None,
          note: str | None = None, due_at: datetime | None = None, sent_at: datetime | None = None,
          reopen: bool = False, campaign: CampaignRef | None = None) -> bool:
    """Move a draft on from exactly the state it was read in: the same state, revision, approval and campaign record
    (so one that has since reached its dispatch stage is not the one that was read). False (and nothing written) when
    anything has moved it since, so a reading taken before another pass or a new approval changed things cannot undo
    them. The campaign record (``campaign``) changes in the same write as the state, and reopening ends the approval
    that held it, so one still on its way can write nothing afterwards."""
    with store.transaction() as conn:
        moved = conn.execute(
            "UPDATE media_email_drafts SET state = ?, delivery_state = ?, delivery_note = ?, due_at = ?, sent_at = ?, "
            "campaign_json = COALESCE(?, campaign_json), attempt = CASE WHEN ? THEN NULL ELSE attempt END, "
            "revision = revision + ?, updated_at = ? "
            "WHERE id = ? AND state = ? AND revision = ? AND attempt IS ? AND campaign_json IS ?",
            (state.value, delivery_state, note, due_at.isoformat() if due_at else None,
             sent_at.isoformat() if sent_at else None, campaign.to_json() if campaign else None, int(reopen),
             int(reopen), now.isoformat(), draft.id, draft.state.value, draft.revision, draft.attempt,
             draft.campaign.to_json() if draft.campaign else None))
        if moved.rowcount and reopen:
            accounts.reset_reopened_draft(store, draft.account_id, draft.id, now)
    return bool(moved.rowcount)


def reopen_queued(store: MediaStore, draft: EmailDraft, now: datetime, note: str | None = None) -> None:
    """Withdraw a local approval while the caller holds the write transaction."""
    store.conn.execute(
        "UPDATE media_email_drafts SET state = ?, delivery_state = NULL, delivery_note = ?, due_at = NULL, "
        "plan_json = ?, revision = revision + 1, updated_at = ? "
        "WHERE id = ? AND revision = ? AND state = ? AND delivery_state = 'queued'",
        (DraftState.AWAITING_APPROVAL.value, note, json.dumps({"at": draft.at}), now.isoformat(),
         draft.id, draft.revision, DraftState.SCHEDULED.value))


def _send_queued(store: MediaStore, clock: Clock, draft_id: str) -> None:
    if airgap.enabled():
        return
    now = clock.now()
    with store.transaction():
        draft = get(store, draft_id)
        if (draft is None or draft.state is not DraftState.SCHEDULED or draft.delivery_state != "queued"
                or not draft.due_at or datetime.fromisoformat(draft.due_at) > now):
            return
        try:
            row, audience, segment = _begin_approval(store, draft, now)
        except DraftConflict as error:
            reopen_queued(store, draft, now, str(error))
            return
    _finish_approval(store, draft, row, audience, segment, clock)


def reconcile_one(store: MediaStore, clock: Clock, draft_id: str) -> None:
    """Bring one email in line with what its tool says. An approval left "sending" by a crash, one whose outcome was
    unknown, and a scheduled email whose time has passed are each looked up there first: it is recorded as sent or
    scheduled if the tool has it so, and put back in review if the tool does not (never sent from here on a guess)."""
    draft = get(store, draft_id)
    if draft is None or draft.state not in (DraftState.APPROVED, DraftState.SCHEDULED, DraftState.SENT):
        return
    if draft.delivery_state == "queued":
        _send_queued(store, clock, draft.id)
        return
    ref, now = draft.campaign, clock.now()
    if draft.delivery_state == "previewed" or (ref is not None and ref.dry_run):
        return
    if draft.state is DraftState.SENT:
        last = datetime.fromisoformat(draft.stats_at) if draft.stats_at else None
        since = datetime.fromisoformat(draft.sent_at) if draft.sent_at else now
        if now - since <= _NUMBERS_FOR and (last is None or now - last >= _NUMBERS_EVERY):
            _read_numbers(store, clock, draft)
        return
    if draft.state is DraftState.APPROVED:
        if draft.delivery_state == "sending" and now - datetime.fromisoformat(draft.updated_at) < _ABANDONED_AFTER:
            return      # still being delivered by this very process
        if ref is None or ref.extra.get(_STAGE) != _DISPATCH:
            # The tool was never asked to send it (that is written down before it is asked), so nothing went out.
            _move(store, draft, DraftState.AWAITING_APPROVAL, now, delivery_state=None, reopen=True,
                  note="Media stopped before it sent this email, so nothing was sent. Approve it again when you are ready.")
            return
    found = accounts.provider_for(store, draft.account_id, live=True)
    if found is None or ref is None or not found[0].owns(ref):
        return      # the tool cannot be asked (not connected, or not the account that made it): nothing is guessed
    provider = found[0]
    try:
        status = provider.read_status(ref)
    except ProviderError:
        return      # the tool could not be asked just now: nothing is guessed, and the next pass asks again
    if status is None:
        return
    name = provider.info.name
    if status.state == "sent":
        if _move(store, draft, DraftState.SENT, now, delivery_state="sent", sent_at=status.at or now):
            _read_numbers(store, clock, get(store, draft_id))
    elif status.state == "scheduled" and draft.state is DraftState.APPROVED:
        _move(store, draft, DraftState.SCHEDULED, now, delivery_state="scheduled", due_at=status.at)
    elif draft.state is DraftState.SCHEDULED and (status.state == "draft" or (
            status.state == "cancelled" and draft.due_at and datetime.fromisoformat(draft.due_at) > now)):
        # A schedule that was answered was taken back before its time, which reaches no one: back to review, with the
        # campaign made ready to be asked about again.
        reset = CampaignRef(ref.provider, ref.campaign_id, ref.dry_run, {**ref.extra, _STAGE: "made"})
        _move(store, draft, DraftState.AWAITING_APPROVAL, now, delivery_state=None, reopen=True, campaign=reset,
              note=f"{name} does not have this email going out. Check it, then approve again.")
    elif status.state in ("draft", "cancelled", "stopped", "gone") and not (
            draft.state is DraftState.APPROVED and draft.delivery_state == "unconfirmed"):
        # The tool was asked to send it and does not say it has gone. The request may still be on its way (here or in
        # another process), or some of the list may already have it: nothing is guessed, and it is never reopened by
        # a pass. The approval that holds it keeps its place, so it can still record how its own request ended. It
        # leaves this state only when the tool says the email went out: neither a draft nor a missing campaign shows
        # that it did not (a campaign that went out can be deleted in the tool afterwards).
        _move(store, draft, DraftState.APPROVED, now, delivery_state="unconfirmed",
              note=f"{name} has not said that this email went out"
                   + (", and shows it as stopped part way, so some people may have it and others not. "
                      if status.state in ("cancelled", "stopped") else ". ")
                   + f"Look in {name} to see whether it did.")


def reconcile(store: MediaStore, clock: Clock) -> None:
    """Reconcile every email that is on its way, scheduled, or recently sent."""
    if not store.switched_on() or not store.exists():
        return
    for draft in list_drafts(store, states=(DraftState.APPROVED, DraftState.SCHEDULED, DraftState.SENT)):
        reconcile_one(store, clock, draft.id)
