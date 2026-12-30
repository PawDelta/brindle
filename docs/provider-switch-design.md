# Provider switch: design

When a session's supervisor reaches its provider's limit, brindle offers to carry the
session on with another provider in the same workspace and branch, and offers to
switch back once the original limit resets. For a person who chose "Switch
automatically" in Settings, brindle moves the supervisor to its own backup without
asking.

**Code:** `src/brindle/provider_switch.py`, table `provider_switches` (db.py),
route `POST /v1/sessions/{root}/provider-switch` (routes_actions.py),
`app/src/components/ProviderSwitch/`. Tests: `tests/test_provider_switch*.py`, and
`tests/test_session_switch_claim.py` for switches that fail partway.

## Decisions made (open to change)

1. **At its limit** means `quota.get(p).limited_until` is later than `now`, or an
   account-wide plan window is measured at 97% or more
   (`provider_health.CLOSING_PERCENT`) and resets more than 20 minutes away. A
   one-model cap (a named window) doesn't count. Claude on an API key is never out
   of quota. Native (local model) is never a source or a target. Only such a limit
   counts (`provider_switch.confirmed_until`): a forecast that a plan will run out, a
   429 (`rate_limited`) or an error run (`erroring`) never warns, offers or moves
   anything. The sweep withdraws (state `withdrawn`) any open offer whose limit is no
   longer confirmed. A withdrawn offer doesn't consume the limit. Automatic token
   saving (`make_it_last`) also waits for 97% usage and a forecast shortfall.
   To conserve Claude earlier, turn on manual saving in any session header.
   Across current and future sessions, automatic worker and reviewer selection
   then prefers eligible alternatives to Claude. Workers can use fallback models
   from other task sizes. Reviewers still follow the rules for independent review.
   Both modes keep a custom agent's instructions when changing models. A custom
   profile with its own model stays pinned, even as the default at 97%.
   Explicit choices and locked model orders still apply. With manual saving on,
   Claude backups in an unlocked `reviewer_fallbacks` list can come after
   eligible non-Claude reviewers, even those outside the list. The dedicated
   Opus escalation after a heavy task fails still applies. Already assigned tasks keep their
   models, even if queued. Running supervisors stay on their provider.
   Turning manual saving off restores each session's automatic settings.
2. **Target**: a provider other than the current one that `preflight.check` finds
   installed, turned on and signed in, that the org policy allows, and that is below
   97% itself. The supervisor's own backups from the Agents page come first, in their
   order (`provider_switch.backups`). They are the models after the first in its Medium
   order, or in `supervisor_profile` and `supervisor_fallbacks` where no such order is
   set. A session has no job size, so another size's models are no backups. Then comes
   the one with the most headroom, a tie going
   in the order claude, codex, antigravity, opencode. If no provider qualifies,
   brindle makes no offer and writes no row; at the limit itself it says the session
   is waiting. The session carries that (`quota_wait` in the session list, its `reset` 0
   when it isn't known) until a sweep finds it no longer true, so an app opened later sees
   it too; the events `provider_switch.waiting` and `provider_switch.wait_over` only
   announce the change. On a backup's provider the supervisor runs that backup's model and
   effort. The first model is no backup, nor is another one on its provider, since a
   supervisor there runs the first: a session started on a backup's provider is asked
   before it moves there.
3. **The person is asked** (`quota_switch` defaults to `"ask"`): an Inbox card (kind
   `provider_switch`) offers Switch or Not now. With `"auto"` the sweep moves the
   supervisor by itself, only to a backup defined for it and never to one billed per
   token. With no backup defined, or none that can run, the card asks. An unanswered
   card never holds up a switch that can go ahead by itself.
   The limit is read again when Switch is pressed. If it has gone, the offer is
   withdrawn, the session stays where it is and the person is told why.
4. **Same workspace and branch.** `switch` calls `sessions.handover_to` with `dest`
   set to the old root's own workspace, so the goal, milestones, workers, queued
   tasks and attached repos move across as they do in a handover. This needs two
   small changes to `handover_to`. It must take a `provider=` argument (today it reuses
   `old.provider`). It also must not hand the session to a live supervisor in that workspace that
   runs on a different provider than the one asked for.
5. **The old supervisor is paused, not closed.** A switch back starts a fresh
   supervisor on the original provider with a new handoff note. It doesn't resume the
   paused one, which wouldn't know what happened on the other provider.
   **A switch leaves one supervisor running however it ends.** The offer's row names
   the new supervisor as soon as it is launched, and the transaction that moves the
   work also marks the switch done and the old supervisor paused. A failure before
   that transaction stops the new one; after it, the old one. If the stop fails or
   brindle dies, the next sweep does it (`settle`, `_recover`), and a restart doesn't
   bring the one to be stopped back. Either one the person has resumed since is left
   alone: the offer's row keeps the pane to stop, and a resume opens another.
   Messages sent during the switch wait, and
   go to whichever supervisor it leaves running (`DB.live_recipient`). That holds for
   what brindle writes to an inbox itself too (a worker's report, a finished job, a plan
   or visual answer), and after a manual switch, however many switches ago the
   supervisor a message names was. The app's message box keeps a queue of its own
   (`brindle.chat`), which follows the same rule: nothing is typed to a supervisor being
   replaced, and the queue moves, in order and with its files, in the transaction that
   moves the mail. The claim waits for a message already being typed, so none is sent
   twice, and a new message never passes a queued one: whichever supervisor is left gets
   the oldest, at once if it is idle. An unspent consent to a visual moves with the mail
   too, along with the request it answers.
   If the switch fails or is withdrawn, all of it stays with the old supervisor, which
   then gets it, from the next sweep if brindle dies first.
   A message whose send was under way when the work moved, and then fails, goes back to
   the queue of the supervisor that has the session now (`DB._requeue_tx`).
   A session never joins a supervisor that another session's switch has launched and not
   yet given its work: if that switch fails, it stops that supervisor.
   A handover to another branch keeps the same rule with a mark (`sessions.STOP_OWED`) on
   the supervisor it still has to stop: the new one until the work moves, then the old one.
   The sweep finishes one that was interrupted. Resuming that supervisor clears its mark.
6. **The handoff note comes from brindle's records only.** It contains the goal,
   each milestone with its last result, the workers (id, profile, status and branch),
   queued tasks, the last 10 inbox messages to or from the root, and the text of the
   last 40 turns of the root's transcript file. brindle doesn't read any CLI
   internals beyond the transcript it already records.
7. **One supervisor per press.** A partial unique index allows one `open` or
   `switching` offer per root. Switch claims the offer with a single
   `UPDATE … SET state='switching' WHERE state='open'`. A second press finds the
   offer taken and returns the same `new_root_id` (or waits for the switch already
   running), so it starts nothing. If the switch fails before the work has moved, the
   offer is marked `failed` and the card shows that failure. The same limit never
   brings the offer back.
8. **Switch back** is offered once, as kind `back` with `back_of` pointing to the
   original switch. brindle offers it when the original provider is in quota again
   and the supervisor it started is still the session's root. If the person
   dismisses it, brindle doesn't offer it again for that switch.
9. **Inbox cards use the existing `InboxItemDTO` fields.** `request_id` holds the
   offer id, `detail` reads "from → to", and `action` is the route above. The app
   card's props (`ProviderSwitchOffer`) are already shaped for a structured DTO.
   **One card per limit** (`provider_switch._alerts`, keyed by provider and reset):
   every session out of quota on it, whatever target each would take, the switches
   already made on it, and the workers whose handover waits on the person
   (brindle.handover: a replacement billed per token, or a task out of handovers)
   share one card. `detail` then ends "· <n> sessions: <ids>" and "· <n> workers:
   <ids>", and the app lists both. One answer (Switch, Not now, Always switch) goes
   to every session (`group_of`); the workers' answer (the card's `choices`, posted
   as `{"offer", "workers"}`) to every worker (`workers_of`). A later session or
   worker on the limit joins the card. Every repo's Inbox that has a member shows
   the whole card, so what it shows is what an answer reaches. Offers back once it
   resets share a card of their own; a failed switch keeps its own.
10. **Only the supervisor switches here.** Running workers are handed over by
   `brindle.handover`, and routing moves new work away from a provider that's out of
   quota.
11. **Where it runs.** `sweep` runs on the daemon's timer, and `inbox_items` is part of
   `service.inbox.items`.

## Open (needs the owner)

c. Should brindle also check right away when `quota.record_limit` fires, instead of waiting for the sweep?
d. Add a structured `ProviderSwitchDTO` to `InboxItemDTO` now (this means
   regenerating the schema and `app/src/api/schema.ts`), or parse it from `detail`?
e. Codex and Antigravity transcripts: what does the tail of each format look like?
   The Claude JSONL text blocks are the only format designed so far.
