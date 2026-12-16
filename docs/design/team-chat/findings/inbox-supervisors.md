# Findings: inbox-supervisors

The inbox-supervisors journey's findings (`app/e2e/real/inbox-supervisors.real.ts`), in the format of README.md.

## F-inbox-supervisors-1: the mention picker shows no Read / Tell / Direct explanation

- UC: UC-20
- journey: inbox-supervisors
- browser: chromium, webkit
- step: UC-20 [picker] typing @member. opens the picker on the member's supervisors with what a mention of one does; picking one tells it, in the member's Inbox
- evidence: app/e2e/out-real/chromium-inbox-supervisors-2/inbox-supervisors.real.ts--2860a-ls-it-in-the-member-s-Inbox-chromium/owner.png (the picker open on `@member.`: two supervisor rows, no explanation)
- suspected cause: app/src/screens/Chat (the composer's mention list) renders only the option rows, with no explanation block for supervisors
- repo: brindle
- state: fixed
- fix: the picker shows the mock-up's line under its supervisor rows (Mentions.tsx)

### Steps to reproduce

1. In a channel the owner and the member are in, with two supervisor sessions of the member's in the linked repository, the owner types `@member.` in the message box.
2. Look at the picker.

### Expected

spec.md UC-20: "Typing `@maya.` ... opens the mention picker with Maya's supervisors and the Read / Tell / Direct explanation". mock.html's `picker` screen shows, under the supervisor rows, what a mention of a teammate's supervisor does (it takes the message as information).

### Actual

The picker lists the member's supervisors (`@member.bench-…`, `@member.layout-…`) under "Supervisors" and nothing else: no element of the list outside its options mentions information, telling or directing. Picking one does tell it (the rest of the step passes).

```text
Error: expect(locator).not.toHaveCount(expected) failed
Locator:  getByTestId('mention-list').locator(':not([role="option"])').filter({ hasText: /information/i })
Expected: not 0
Received: 0
```

### Log

Nothing in the server's or daemons' logs: the app renders no explanation.

## F-inbox-supervisors-2: the owner's Inbox card for a teammate's note to their session has no pass-on choice

- UC: UC-23
- journey: inbox-supervisors
- browser: chromium, webkit
- step: UC-23 [inbox] the member tells one of the owner's sessions something; the owner's Inbox card offers to pass it on, as information by default or as an instruction, and the channel says which
- evidence: app/e2e/out-real/chromium-inbox-supervisors-2/inbox-supervisors.real.ts--f42ef--and-the-channel-says-which-chromium/owner.png (the card "@member told your session in #…", Show and Open only)
- suspected cause: app/src/screens/Inbox/ChatRows.tsx renders a `chat_told` row like any chat row; nothing in app/src offers passing a note on as information or as an instruction
- repo: both
- state: fixed
- fix: the card offers the mock-up's pass-on choice (75c13383, PassOn.tsx); the daemon's tell records it with
  the server (POST .../messages/{seq}/passed) and the message says who got it and how. The step still failed
  because its session existed only on the server, so there was none on the owner's machine to pass to; it now
  starts a scripted Claude Code session there. The step passed in Chromium and WebKit

### Steps to reproduce

1. In a shared channel, the member mentions one of the owner's supervisors (`@owner.<tag>`) with a note and sends it.
2. The owner opens their Inbox; under From the team, the card "@member told your session in #…": Show.

### Expected

spec.md UC-23: "The Inbox card from Jon (a teammate told one of David's sessions something): David passes it on, as information (the default) or as an instruction; the channel and the transcript say which". mock.html's `inbox` screen shows that card with the choice, information preselected.

### Actual

The card shows the note with Show and Open; once shown there is no control to pass it on, and no choice of information or instruction.

```text
Error: expect(locator).toHaveValue(expected) failed
Locator: locator('[data-testid="chat-row"][data-kind="chat_told"]').filter({ hasText: 'can the rewrite keep the old doc ids …' }).getByRole('combobox')
Expected: "information"
Error: element(s) not found
```

### Log

Nothing relevant: the app has no such control.

## F-inbox-supervisors-3: a supervisor's update in the channel shows no supervisor chip

- UC: UC-39
- journey: inbox-supervisors
- browser: chromium, webkit
- step: UC-39 [channel] the owner's supervisor's update reads in the member's channel as the supervisor's: an update, under its chip with its tag and its owner; the owner's channel shows the same
- evidence: app/e2e/out-real/chromium-inbox-supervisors-3/inbox-supervisors.real.ts--a1eb8-er-s-channel-shows-the-same-chromium/member.png (the update under the owner's own name)
- suspected cause: the server's chat send (pawdelta-web backend, the `_send_body` path for a post made `as` a session) stores the message's session as `{"id"}` with no `tag`, and the app's MessageRow shows the SupervisorChip only when `message.session?.tag` is set and the sender is a supervisor; one of the two drops it
- repo: both
- state: fixed (the server batch on pawdelta-web session-4 keeps the session's tag; UC-39 passed in the journey against it)

### Steps to reproduce

1. A supervisor session of the owner's (tag `index-…`) in the channel's linked repository posts an update to the channel as the session (s2's post verb: `POST …/messages` with `as` the session and kind `update`).
2. The member opens the channel.

### Expected

spec.md UC-39: "A supervisor posts an update in the channel (the 10:52 update from `david.index`)". mock.html's `channel` screen shows that message under the supervisor's chip (`david.index`, its owner's colour), marked as an update.

### Actual

The update's row has no `supervisor-chip`; it reads as the owner's own message. The same on the owner's screen.

```text
Error: expect(locator).toContainText(expected) failed
Locator: getByRole('log', { name: 'Messages' }).getByTestId('message-row').filter({ hasText: 'every segment swap publishes a generation number …' }).getByTestId('supervisor-chip')
Expected substring: "index-…"
Error: element(s) not found
```

### Log

The server's log has no error: the post is accepted (HTTP 200).

## F-inbox-supervisors-4: a supervisor's name on its message cannot be clicked to open its transcript

- UC: UC-32
- journey: inbox-supervisors
- browser: chromium, webkit
- step: UC-32 [transcript, channel] clicking a supervisor's name on its message opens its transcript
- evidence: app/e2e/out-real/chromium-inbox-supervisors-3/inbox-supervisors.real.ts--7ac2d-essage-opens-its-transcript-chromium/member.png
- suspected cause: the same as F-inbox-supervisors-3: with no supervisor chip on the message there is no name to click (MessageRow's SupervisorChip is the link to the transcript)
- repo: both
- state: fixed

### Steps to reproduce

1. As in F-inbox-supervisors-3, a supervisor of the owner's posts an update in the channel.
2. The member clicks the supervisor's name on that message.

### Expected

spec.md UC-32: "Clicking a supervisor's name, or its row in Active work, opens its transcript". mock.html's `transcript` screen, opened from the channel's supervisor chip.

### Actual

The message has no supervisor chip, so nothing opens the transcript from the channel (the Active work row does: the other UC-32 step passes). The step times out waiting for the chip.

### Log

Nothing relevant.

## F-inbox-supervisors-5: the sender of a supervisor's work request has no way to delete it

- UC: UC-53
- journey: inbox-supervisors
- browser: chromium, webkit
- step: UC-53 [channel] the owner deletes their supervisor's work request to the member from its card; the member's card shows it withdrawn
- evidence: app/e2e/out-real/chromium-inbox-supervisors-4/inbox-supervisors.real.ts--49074-r-s-card-shows-it-withdrawn-chromium/owner.png (the owner's card: no Delete)
- suspected cause: app/src/screens/Chat/WorkRequest.tsx offers the card's actions to the assignee (Accept, Reject) and none to the sender, though the server takes `delete` from the sender while the request is submitted (backend/pro_api/chat_requests.py)
- repo: brindle
- state: fixed (the daemon offers and takes `delete` from the sender, routes_chat `_request_dto` and `chat_act`; the card has Delete the request; tests/test_work_requests.py, app/src/screens/Chat/WorkRequest.test.tsx)

### Steps to reproduce

1. A supervisor of the owner's sends the member a work request in a shared channel (s2's request verb).
2. The owner looks at the request's card in the channel, and opens it.

### Expected

spec.md UC-53: "A supervisor sends a teammate a work request ...: the sender can delete it". mock.html's `channel` screen gives the sender "Delete the request" on that card; the member's card then shows it withdrawn.

### Actual

The owner's card has no button matching delete, on the card or its page.

```text
Error: expect(locator).toHaveCount(expected) failed
Locator:  locator('[data-testid="work-request"][data-request="wr_…"]').getByRole('button', { name: /delete/i })
Expected: 1
Received: 0
```

### Log

Nothing relevant: the app sends no delete.

## F-inbox-supervisors-6: the harness cannot let Accept start a session: it would fetch origin from github.com

- UC: UC-41
- journey: inbox-supervisors
- browser: chromium, webkit
- step: UC-41 [a2a] accepting planner-bot's request starts a session under the restricted preset, and the exchange list follows it to finished
- evidence: before the fix, a run that clicked Accept showed "couldn't fetch origin/main, and a new session branch starts only from it as just fetched" on the owner's request page; with it, Accept starts a restricted session in Chromium and WebKit
- suspected cause: the journey's checkouts have origin github.com/acme/search, the address the channel's link names; Accept starts the session from origin/main as just fetched, and journeys go to no network
- fix: each checkout's origin is a local bare repository (`stand_in_origin` in scripts/team_chat_scripted_owner.py), reached through a git remote helper (`remote.origin.vcs`), so `git remote get-url origin` still says the github address (url.insteadOf would rewrite it). It serves fetches and refuses pushes, and the owner's daemon runs with `GIT_ALLOW_PROTOCOL=file:journey`, so git reaches no network
- repo: harness
- state: fixed

### Steps to reproduce

1. planner-bot asks the owner for work in a channel whose linked checkout is on the owner's machine (the driver's `/migration` session).
2. The owner opens the request and clicks Accept.

### Expected

spec.md UC-41: accepting starts a session under the restricted preset; the exchange list follows it to finished.

### Actual (before the fix)

Accept is enabled, as it should be. The step stopped there: clicking it made the owner's daemon fetch github.com/acme/search, which the journey must not do (and which fails: "couldn't fetch origin/main").

### Log

None: nothing is sent.

## F-inbox-supervisors-7: the owner's daemon does not see the org grants the journey saves, so the card has no Allow

- UC: UC-24
- journey: inbox-supervisors
- browser: chromium, webkit
- step: UC-24 [permission, inbox] the owner's Inbox card for the request has Deny, Allow once and Allow; Later sets it aside still counted and answerable; Allow once lets the session go on
- evidence: app/e2e/out-real/chromium-inbox-supervisors-5/inbox-supervisors.real.ts--c2bbb-once-lets-the-session-go-on-chromium/owner.png (the card "brindle asks to allow pushes into main @ staging": Deny, Allow once, Dismiss; "org …'s policy sets no permission_grants")
- suspected cause: the harness. A daemon refetches the org's policy only once its entitlement names a newer policy version (brindle.pro.team_policy.current_policy), and the entitlement is reissued hours later, so the policy the driver saved was never read. The driver now drops the owner's cached copy after saving (the daemon reads the policy as one started after it was set), and the card offers Allow
- repo: harness
- state: not-a-bug

### Steps to reproduce

1. The driver's `/migration`: the org's policy saved to let members keep approvals, then the owner's scripted Claude Code session asks to `git push staging HEAD:main` (held for the owner's answer).
2. The owner opens their Inbox and looks at the card.

### Expected

spec.md UC-24 and mock.html's `permission` screen: the card offers Deny, Allow once and Allow, with Later setting it aside.

### Actual

Before the driver dropped the cached policy: Deny and Allow once, and no Allow, the card saying the org's policy sets no permission_grants (the stale copy). The step was wrong (its setup), not the product.

### Log

The owner daemon's log has no error for the policy save (HTTP 200).

## F-inbox-supervisors-8: a teammate's note to the owner's Claude Code session never reaches its terminal

- UC: UC-66
- journey: inbox-supervisors
- browser: chromium, webkit
- step: UC-66 [session] the member's note to the owner's Claude Code session arrives in its terminal as one delivered line tagged with the member
- evidence: app/e2e/out-real/chromium-inbox-supervisors-5/inbox-supervisors.real.ts--3e2ff-line-tagged-with-the-member-chromium/pane.txt (the session's terminal: brindle's own notices, no line from the member); the owner daemon's inbox table: the note queued as `held` (for read_messages), `noticed_at` empty
- suspected cause: an interactive Claude Code lead takes its mail in pull mode (`agents.pulls_messages`): a teammate's note is queued for read_messages (`DB.enqueue_held`, `message.queued` with `held: true`) and the terminal gets at most a notice, "N new messages (from …). Call read_messages.", never the note's own line; spec.md asks for the note itself as one delivered line tagged with the teammate. (In this run not even the notice came: the scripted stand-in never calls read_messages, so an earlier notice stayed outstanding and held the next one back; that part is the stand-in's)
- repo: brindle
- state: fixed
- fix: agents.send_message no longer holds a teammate's note (a `remote:` sender) for read_messages in
  pull mode: it is delivered as its own line, `[@member (remote teammate, information only)] <note>`
  (wake.remote_who now tags the sender with `@`); tests/test_message_pull.py
  test_a_teammates_note_reaches_a_pull_mode_lead_as_its_own_line

### Steps to reproduce

1. The owner has a Claude Code session in a checkout the channel links, at its prompt.
2. The member, in that channel's Active work, uses Tell on the session and sends a note.
3. Look at the session's terminal.

### Expected

spec.md UC-66: the note arrives in the session's terminal as one delivered line tagged with the member (`@member`), and the session takes it as its next turn. mock.html's `session` screen shows that line.

### Actual

The note is posted in the channel (the member sees it) and queued on the owner's daemon for the session as held mail, for read_messages; the terminal shows no line with the note.

### Log

The owner daemon's events: `message.queued` for the session, `sender_id` `remote:person:member`, `held: true`; no delivery after it.

## F-inbox-supervisors-9: the member's answer to a supervisor's thread question is not passed to that supervisor

- UC: UC-40
- journey: inbox-supervisors
- browser: chromium, webkit
- step: UC-40 [thread, inbox] the owner's supervisor asks the member a question in its update's thread; it waits in the member's Inbox, Open goes to the thread, and the member's answer reaches that supervisor as information and shows in the owner's thread
- evidence: the owner daemon's queued mail for the session (the driver's `/mail`): nothing from the member after the answer; the owner daemon's inbox table has no row for it
- suspected cause: src/brindle/pro/session_log.py `deliver_mail` passes a thread reply to a session only when the thread's root message is itself the session's `question`; here, as in mock.html's "Generation numbers" thread, the question is a reply in the thread of the session's update, so the answer is not passed on
- repo: brindle
- state: fixed
- fix: session_log.deliver_mail passes a reply on to the session whose question it answers, the newest
  question before it in the thread, root or reply; the chat link reads the thread first (`fill`) when its
  root or a reply in it is the person's (`asks_in`), as a channel's log holds only the reply pointers;
  tests/test_session_log.py test_s2_an_answer_to_a_question_asked_as_a_reply_reaches_the_session_that_asked

### Steps to reproduce

1. The owner's Claude Code session posts an update in the channel, then a question to the member in that update's thread (expects an answer).
2. The member opens the question from their Inbox and answers it in the thread.
3. Look at the owner daemon's queued mail for the session.

### Expected

spec.md UC-40 ("answering it in the thread reaches that supervisor as information"): an item of mail for the session that asked, from the member, as information (what `deliver_mail` queues for a question that is a thread's root: "<handle> answered your question in its thread.").

### Actual

The question waits in the member's Inbox and Open goes to the thread; the answer shows in both people's threads. Nothing is queued for the session.

### Log

The owner daemon's events have no `message.queued` for the session after the answer.

## F-inbox-supervisors-10: the member's open channel does not show planner-bot's withdrawal until it is opened again

- UC: UC-43
- journey: inbox-supervisors
- browser: chromium, webkit
- step: UC-43 [a2a] planner-bot withdraws its request: the member's card shows it withdrawn, with nothing left to do
- evidence: app/e2e/out-real/chromium-inbox-supervisors-4/inbox-supervisors.real.ts--5b4af-awn-with-nothing-left-to-do-chromium/member.png (the card still "submitted" 30 seconds after the withdrawal)
- suspected cause: the work-request card (app/src/screens/Chat/WorkRequest.tsx) takes its state when the channel loads and nothing updates it when the request changes on the server (no chat event for a request's state reaches the open channel, or the app ignores it)
- repo: brindle
- state: fixed (the server's `request` person event: chat_link publishes chat.changed naming the request, and `useWorkRequest` reads it again; app/src/screens/Chat/WorkRequest.test.tsx)

### Steps to reproduce

1. planner-bot sends the member a work request in a channel; the member has the channel open and sees the card, waiting.
2. planner-bot withdraws it (A2A CancelTask; the task is then TASK_STATE_CANCELED).
3. Watch the member's card; then leave the channel and open it again.

### Expected

spec.md UC-43: "The sender deletes its request; the card shows it was withdrawn". mock.html's `a2a` screen: the card withdrawn, with nothing left to do.

### Actual

The open card stays "submitted" (still waiting on the member) for 30 seconds. Opened again, the card shows it withdrawn (the rest of the step passes).

UC-41 checks this too: the owner completes the request while the member has the channel open, and the card stays "working" until it is opened again. That step carries no mark, so it fails until this is fixed.

```text
Error: expect(locator).toHaveAttribute(expected) failed
Locator:  locator('[data-testid="work-request"][data-request="wr_…"]')
Expected: "canceled"
Received: "submitted"
```

### Log

Nothing in the logs: A2A CancelTask answers TASK_STATE_CANCELED.

## F-inbox-supervisors-11: the member's open request page does not show planner-bot's answer until it is opened again

- UC: UC-44
- journey: inbox-supervisors
- browser: chromium, webkit
- step: UC-44 [a2a] the member's supervisor's clarifying question and planner-bot's answer show in the exchange list
- evidence: app/e2e/out-real/chromium-inbox-supervisors-4/inbox-supervisors.real.ts--03f79-r-show-in-the-exchange-list-chromium/member.png (the exchange list with the question and no answer)
- suspected cause: as F-inbox-supervisors-10: the request page's exchange list (app/src/screens/Chat/WorkRequest.tsx) is read once and not updated when planner-bot answers
- repo: brindle
- state: fixed (as F-inbox-supervisors-10; app/src/screens/Chat/WorkRequest.test.tsx)

### Steps to reproduce

1. planner-bot sends the member a work request; the member's supervisor asks it a clarifying question (the task is then TASK_STATE_INPUT_REQUIRED); the member has the request's page open.
2. planner-bot answers (A2A SendMessage; the task is TASK_STATE_SUBMITTED again).
3. Watch the page's exchange list; then open the channel and the request again.

### Expected

spec.md UC-44: "A clarifying question from the supervisor and the sender's answer show in the exchange list". mock.html's `a2a` screen shows both.

### Actual

The open page shows the question and not the answer for 30 seconds; opened again, the answer is there (the rest of the step passes).

```text
Error: expect(locator).toContainText(expected) failed
Locator: getByTestId('work-request-page').getByTestId('request-exchange').locator('[data-exchange="answer"]')
Error: element(s) not found
```

### Log

Nothing in the logs: the answer is accepted (the task moves to TASK_STATE_SUBMITTED).

## F-inbox-supervisors-12: a mention of a supervisor whose owner is not in the channel is plain text: no offer to add its owner

- UC: UC-22
- journey: inbox-supervisors
- browser: chromium, webkit
- step: UC-22 [channel] mentioning a supervisor whose owner is not in the channel offers to add its owner, the member, who is then told of the message
- evidence: app/e2e/out-real/chromium-inbox-supervisors-2/inbox-supervisors.real.ts--0b288-is-then-told-of-the-message-chromium/owner.png (the owner's message "@member.layout-… the reader expects v2 …" sent, with no line under it); trace.zip in the same folder
- suspected cause: the composer makes a mention only from the picker's options, and the picker offers only sessions offered in this channel (a session is offered only in channels its owner is in), so `@member.<tag>` typed out goes as plain text and the server, seeing no mention of a session, adds no `owner_not_member` notice (MessageRow.tsx renders that notice when it comes)
- repo: both
- state: fixed
- fix: the server reads the typed handle, sends the `owner_not_member` notice and tells the owner of the
  message when they are added (pawdelta-web session-4, team-chat/fix-server-last); the app renders the notice
  and adds the owner (75c13383, ChatMarks.test.tsx). The step passed in Chromium and WebKit

### Steps to reproduce

1. The member has a supervisor (tag `layout-…`) offered in a channel they share with the owner.
2. The owner makes a private channel linking the same repository, without the member, and sends "@member.layout-… the reader expects v2" there (typing `@member.` offers nothing, so the handle is typed out).
3. Look under the owner's message.

### Expected

spec.md UC-22: "Mentioning a supervisor whose owner is not in the channel offers the owner instead". mock.html's `channel` screen: under the message, a line saying the session's owner is not in the conversation, with Add.

### Actual

The message is sent as plain text; no line under it.

```text
Error: expect(locator).toHaveCount(expected) failed
Locator:  getByRole('log', { name: 'Messages' }).locator('li[data-notice="owner_not_member"]')
Expected: 1
Received: 0
```

### Log

Nothing relevant: the post is accepted.

## F-inbox-supervisors-14: setting a permission request aside (Later) takes it out of the Inbox and its count

- UC: UC-24
- journey: inbox-supervisors
- browser: chromium, webkit
- step: UC-24 [permission, inbox] the owner's Inbox card for the request has Deny, Allow once and Allow; Later sets it aside still counted and answerable; Allow once lets the session go on
- evidence: app/e2e/out-real/chromium-inbox-supervisors-5/inbox-supervisors.real.ts--c2bbb-once-lets-the-session-go-on-chromium/owner.png (after Dismiss, away and back: the Inbox "All clear", nothing waiting, while the session in the sidebar is still Waiting)
- suspected cause: app/src/screens/Inbox/PermissionAsks.tsx: the card's quiet action is Dismiss, which sends the item's `dismiss` inbox action ("Dismissed. Requests remain pending."), and a dismissed item leaves the Inbox and its count; the mock-up's Later sets it aside on the card, still listed and counted, with Answer now
- repo: brindle
- state: fixed
- fix: the permission cards offer Later in place of Dismiss: nothing is sent, the card reads set aside with
  Answer now, and it stays listed and counted (PermissionAsks.tsx)

### Steps to reproduce

1. The owner's Claude Code session asks to push (held for the owner's answer); the owner's Inbox shows its card, Waiting on you 1.
2. On the card, click Dismiss (the mock-up's Later).
3. Go to a channel and back to the Inbox.

### Expected

spec.md UC-24, mock.html's `permission` screen: "Later" sets it aside: "It stays here and in your Inbox, still waiting on you", the card reading "Set aside · still waiting on you" with Answer now, the request still counted.

### Actual

The card is gone and the Inbox reads All clear, though the session still waits on the owner (the sidebar shows it Waiting). The request can be answered only from elsewhere.

```text
Error: expect(locator).toHaveCount(expected) failed
Locator:  getByTestId('permission-card').filter({ hasText: /pushes into main/ }).getByRole('button', { name: 'Allow once', exact: true })
Expected: 1
Received: 0
```

### Log

Nothing relevant: the dismiss is accepted.

## F-inbox-supervisors-15: sometimes the member's open Inbox does not show the owner's second direct message (intermittent)

- UC: UC-27
- journey: inbox-supervisors
- browser: chromium
- step: UC-27 [inbox] the owner's direct messages are one row in the member's Inbox: a second message keeps one row, now with the newest message and a count of two
- evidence: trace app/e2e/out-real/chromium-inbox-supervisors-1/inbox-supervisors.real.ts--b173b--message-and-a-count-of-two-chromium/trace.zip, run folder /private/var/folders/1q/x79_pdgj2nn633kkwj_gstmh0000gn/T/team-chat-e2e-yg0l_v5q; screenshots member.png and owner.png beside the trace
- suspected cause: unknown. The first message reached the member's open Inbox live, but the second never did. The member's live update for the direct message seems to be lost, either in the server's push to the member or in the app's merge of a second event into an existing row. This looks like the same family as F-inbox-supervisors-10 and -11, where an open page misses a live change.
- repo: both
- state: fixed (the server now writes an `inbox` person event for a direct message, so the daemon reads the feed at once instead of at its 30-second poll; and `inbox_team.poll` drops a feed read begun before one already kept, so the watch's older poll answering last cannot put the first message back; tests/test_inbox_team.py)

### Steps to reproduce

1. `BRINDLE_SERVER_REPO=<the server repository> uv run python scripts/team_chat_browser_journey.py --journey inbox-supervisors --browser chromium --keep`, part 1.
2. The owner sends the member a direct message, and the member's Inbox shows its row.
3. The member stays on the Inbox while the owner sends a second message in the same direct message.

It is intermittent. The step passed in this branch's own Chromium and WebKit runs, and failed once, in a Chromium run of every journey back to back. The step carries no finding mark: a mark would make every run where it passes an error. A failure leaves this entry open and fails the run, so look at the trace.

### Expected

spec.md UC-27, and mock.html's `inbox` screen (a direct message's row under From the team): one row per direct message. When a second message arrives, the open Inbox updates that row in place to the newest message, with a count of two, and the sidebar's number follows.

### Actual

After 30 seconds the member's row still showed the first message, "I told your index supervisor fta3jj", with no count, and the Inbox and the sidebar still said 1. The owner's conversation shows that both messages were sent (owner.png).

```text
Error: expect(locator).toContainText(expected) failed

Locator: locator('[data-testid="chat-row"][data-kind="chat_direct"][data-key*="ba782003bb121a500446ab79f3a5db47"]')
Expected substring: "about the version byte pq5k5n"
Received string:    "O@owner sent you a message in a direct messageI told your index supervisor fta3jjjust nowShowOpen"
Timeout: 30000ms

Call log:
  - Expect "toContainText" locator('[data-testid="chat-row"][data-kind="chat_direct"][data-key*="ba782003bb121a500446ab79f3a5db47"]') with timeout 30000ms
  - waiting for locator('[data-testid="chat-row"][data-kind="chat_direct"][data-key*="ba782003bb121a500446ab79f3a5db47"]')
    64 × locator resolved to <div data-part="team" data-from="person" class="iq-item new" data-state="unread" data-testid="chat-row" data-kind="chat_direct" aria-label="@owner in a direct message" data-key="chat_direct:chat-dm:ba782003bb121a500446ab79f3a5db47:">…</div>
       - unexpected value "O@owner sent you a message in a direct messageI told your index supervisor fta3jjjust nowShowOpen"
```

### Log

```text
==> server.log <==
seeded; serving http://127.0.0.1:62134
StreamableHTTP session manager started
{"_aws": {"Timestamp": 1797086942943, "CloudWatchMetrics": [{"Namespace": "Brindle/Chat", "Dimensions": [["ChatTable"]], "Metrics": [{"Name": "chat_threads_in_use", "Unit": "Count"}, {"Name": "chat_calls_waiting", "Unit": "Count"}, {"Name": "default_threads_in_use", "Unit": "Count"}, {"Name": "default_calls_waiting", "Unit": "Count"}, {"Name": "connections", "Unit": "Count"}]}]}, "ChatTable": "local", "chat_threads_in_use": 0, "chat_calls_waiting": 0, "default_threads_in_use": 0, "default_calls_waiting": 0, "connections": 2}
{"_aws": {"Timestamp": 1797087002946, "CloudWatchMetrics": [{"Namespace": "Brindle/Chat", "Dimensions": [["ChatTable"]], "Metrics": [{"Name": "chat_threads_in_use", "Unit": "Count"}, {"Name": "chat_calls_waiting", "Unit": "Count"}, {"Name": "default_threads_in_use", "Unit": "Count"}, {"Name": "default_calls_waiting", "Unit": "Count"}, {"Name": "connections", "Unit": "Count"}]}]}, "ChatTable": "local", "chat_threads_in_use": 0, "chat_calls_waiting": 0, "default_threads_in_use": 0, "default_calls_waiting": 0, "connections": 2}
{"_aws": {"Timestamp": 1797087062950, "CloudWatchMetrics": [{"Namespace": "Brindle/Chat", "Dimensions": [["ChatTable"]], "Metrics": [{"Name": "chat_threads_in_use", "Unit": "Count"}, {"Name": "chat_calls_waiting", "Unit": "Count"}, {"Name": "default_threads_in_use", "Unit": "Count"}, {"Name": "default_calls_waiting", "Unit": "Count"}, {"Name": "connections", "Unit": "Count"}]}]}, "ChatTable": "local", "chat_threads_in_use": 0, "chat_calls_waiting": 0, "default_threads_in_use": 0, "default_calls_waiting": 0, "connections": 2}
==> daemon-owner.log <==
brindle: snapshot read waited 0.00s, rendered in 0.02s
brindle: snapshot read waited 0.00s, rendered in 0.01s
daemon sweep summary at=1797086947.116 tmux_panes cpu_ms=155.8 process_cpu_ms=180.6 wall_ms=343.3 subprocesses=35 runs=35 | event_feed cpu_ms=35.4 process_cpu_ms=178.5 wall_ms=310.4 subprocesses=0 runs=215 | daemon_health cpu_ms=27.9 process_cpu_ms=27.9 wall_ms=228.6 subprocesses=0 runs=11 | share_invites cpu_ms=20.5 process_cpu_ms=31.0 wall_ms=23.6 subprocesses=0 runs=11 | org_status cpu_ms=18.5 process_cpu_ms=48.6 wall_ms=50.7 subprocesses=0 runs=2
brindle: snapshot read waited 0.00s, rendered in 0.01s
daemon sweep summary at=1797087007.118 tmux_panes cpu_ms=320.6 process_cpu_ms=359.4 wall_ms=691.3 subprocesses=75 runs=75 | event_feed cpu_ms=73.6 process_cpu_ms=371.8 wall_ms=639.2 subprocesses=0 runs=450 | daemon_health cpu_ms=58.8 process_cpu_ms=58.9 wall_ms=259.6 subprocesses=0 runs=23 | share_invites cpu_ms=46.3 process_cpu_ms=73.6 wall_ms=54.4 subprocesses=0 runs=23 | readiness cpu_ms=35.5 process_cpu_ms=35.9 wall_ms=36.1 subprocesses=0 runs=23
daemon sweep summary at=1797087067.121 tmux_panes cpu_ms=510.6 process_cpu_ms=549.9 wall_ms=1067.3 subprocesses=113 runs=113 | event_feed cpu_ms=105.8 process_cpu_ms=567.2 wall_ms=981.9 subprocesses=0 runs=686 | daemon_health cpu_ms=88.4 process_cpu_ms=88.7 wall_ms=289.4 subprocesses=0 runs=35 | share_invites cpu_ms=70.3 process_cpu_ms=113.6 wall_ms=82.4 subprocesses=0 runs=35 | readiness cpu_ms=53.7 process_cpu_ms=54.4 wall_ms=54.4 subprocesses=0 runs=35
brindle: snapshot read waited 0.00s, rendered in 0.01s
brindle: snapshot read waited 0.00s, rendered in 0.01s
==> daemon-member.log <==
brindle: snapshot read waited 0.00s, rendered in 0.01s
brindle: snapshot read waited 0.00s, rendered in 0.01s
brindle: snapshot read waited 0.00s, rendered in 0.01s
brindle: snapshot read waited 0.00s, rendered in 0.01s
brindle: snapshot read waited 0.00s, rendered in 0.01s
daemon sweep summary at=1797086950.110 tmux_panes cpu_ms=169.6 process_cpu_ms=195.9 wall_ms=378.0 subprocesses=38 runs=38 | event_feed cpu_ms=35.7 process_cpu_ms=182.4 wall_ms=327.5 subprocesses=0 runs=216 | daemon_health cpu_ms=34.7 process_cpu_ms=34.8 wall_ms=35.0 subprocesses=0 runs=11 | share_invites cpu_ms=23.4 process_cpu_ms=34.8 wall_ms=26.2 subprocesses=0 runs=11 | org_status cpu_ms=21.6 process_cpu_ms=59.9 wall_ms=58.9 subprocesses=0 runs=2
brindle: snapshot read waited 0.00s, rendered in 0.01s
brindle: snapshot read waited 0.00s, rendered in 0.01s
brindle: snapshot read waited 0.00s, rendered in 0.01s
brindle: snapshot read waited 0.00s, rendered in 0.01s
daemon sweep summary at=1797087010.114 tmux_panes cpu_ms=368.5 process_cpu_ms=434.2 wall_ms=822.2 subprocesses=81 runs=81 | event_feed cpu_ms=74.1 process_cpu_ms=412.5 wall_ms=720.4 subprocesses=0 runs=447 | daemon_health cpu_ms=73.8 process_cpu_ms=74.4 wall_ms=74.7 subprocesses=0 runs=23 | share_invites cpu_ms=52.6 process_cpu_ms=84.0 wall_ms=61.2 subprocesses=0 runs=23 | readiness cpu_ms=43.4 process_cpu_ms=44.0 wall_ms=44.2 subprocesses=0 runs=23
brindle: snapshot read waited 0.00s, rendered in 0.01s
brindle: snapshot read waited 0.00s, rendered in 0.01s
brindle: snapshot read waited 0.00s, rendered in 0.01s
brindle: snapshot read waited 0.00s, rendered in 0.01s
brindle: snapshot read waited 0.00s, rendered in 0.01s
daemon sweep summary at=1797087070.117 tmux_panes cpu_ms=567.3 process_cpu_ms=647.5 wall_ms=1253.6 subprocesses=124 runs=124 | event_feed cpu_ms=111.3 process_cpu_ms=624.1 wall_ms=1102.8 subprocesses=0 runs=683 | daemon_health cpu_ms=108.6 process_cpu_ms=109.3 wall_ms=115.1 subprocesses=0 runs=35 | share_invites cpu_ms=79.0 process_cpu_ms=128.0 wall_ms=91.9 subprocesses=0 runs=35 | readiness cpu_ms=63.9 process_cpu_ms=65.0 wall_ms=64.9 subprocesses=0 runs=35
brindle: snapshot read waited 0.00s, rendered in 0.01s
brindle: snapshot read waited 0.00s, rendered in 0.01s
```

## F-inbox-supervisors-16: the mention picker stays closed when "@" is typed before the channel's people have arrived

- UC: UC-20, UC-21, UC-22
- journey: inbox-supervisors
- browser: chromium
- step: UC-20 [picker] typing @member. opens the picker on the member's supervisors with what a mention of one does; picking one tells it, in the member's Inbox
- evidence: app/e2e/out-real/chromium-inbox-supervisors-2 (UC-20's and UC-21's traces: `/v1/chat/people` answered with both sessions, the box holds "@member." and no picker is open)
- suspected cause: app/src/screens/Session/Visuals/Mentions.tsx `useChatMentions` ignores a keystroke while the people are loading, and nothing reads the box again when they arrive
- repo: brindle
- state: fixed (the hook reads the focused box once the people arrive; app/src/screens/Session/Chat/ChatBox.test.tsx)

### Steps to reproduce

1. Open a channel and type `@` and a teammate's name straight away, before the people are read.
2. Look for the picker.

### Expected

spec.md UC-20 to UC-22: the picker opens on what is typed.

### Actual

No picker until another key is typed.

## F-inbox-supervisors-17: one's own Claude Code session opens from Active work as a transcript that cannot be read

- UC: UC-66, UC-32
- journey: inbox-supervisors
- browser: chromium, webkit
- step: UC-66 [session] the member's note to the owner's Claude Code session arrives in its terminal as one delivered line tagged with the member
- evidence: app/e2e/out-real/chromium-inbox-supervisors-5 (UC-66's error-context.md: "main · read-only transcript", "not_found (HTTP 404)")
- suspected cause: app/src/screens/Chat/ActiveWork.tsx `openLog` (and MessageRow.tsx's supervisor name and chip) open the server's transcript for every row, one's own too
- repo: brindle
- state: fixed (one's own session on this machine opens as itself, as mock.html's `openSv` does; app/src/screens/Chat/ActiveWork.test.tsx, Chat.test.tsx)

### Steps to reproduce

1. With a Claude Code session in a linked repository, open Active work and click your own session's tag.

### Expected

The session, on its terminal.

### Actual

A read-only transcript that says it cannot be read.
