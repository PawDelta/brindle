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
- state: open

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
- repo: brindle
- state: open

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
- state: open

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
- state: open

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
- state: open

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
- evidence: the step stops before Accept on purpose (`app/e2e/real/inbox-supervisors.real.ts`); an earlier run that clicked it: the owner's request page showed "couldn't fetch origin/main, and a new session branch starts only from it as just fetched" (app/e2e/out-real/chromium-inbox-supervisors-4/, the UC-41 step's owner.png)
- suspected cause: the journey's checkouts have origin github.com/acme/search, the address the channel's link names; Accept starts the session from origin/main as just fetched, and journeys go to no network. Serving that address locally without changing what `git remote get-url origin` says needs a harness design (git's url.insteadOf rewrites get-url too)
- repo: harness
- state: open

### Steps to reproduce

1. planner-bot asks the owner for work in a channel whose linked checkout is on the owner's machine (the driver's `/migration` session).
2. The owner opens the request and clicks Accept.

### Expected

spec.md UC-41: accepting starts a session under the restricted preset; the exchange list follows it to finished.

### Actual

Accept is enabled, as it should be. The step stops there: clicking it makes the owner's daemon fetch github.com/acme/search, which the journey must not do (and which fails: "couldn't fetch origin/main").

### Log

None: nothing is sent.

## F-inbox-supervisors-7: the owner's daemon does not see the org grants the journey saves, so the card has no Allow

- UC: UC-24
- journey: inbox-supervisors
- browser: chromium, webkit
- step: UC-24 [permission, inbox] the owner's Inbox card for the request has Deny, Allow once and Allow; Later sets it aside still counted and answerable; Allow once lets the session go on
- evidence: app/e2e/out-real/chromium-inbox-supervisors-5/inbox-supervisors.real.ts--c2bbb-once-lets-the-session-go-on-chromium/owner.png (the card "brindle asks to allow pushes into main @ staging": Deny, Allow once, Dismiss; "org …'s policy sets no permission_grants")
- suspected cause: the driver saves the org's permission_grants through the owner's daemon (`PUT /v1/org-permissions/policy`, as an admin does in the org's permissions) before the session starts, yet the card still reads the policy as having none: the daemon reads the org policy from its cached copy (brindle.pro.team_policy.load_cached), which that save may not refresh. Not yet told apart from a product bug
- repo: harness
- state: open

### Steps to reproduce

1. The driver's `/migration`: the org's policy saved to let members keep approvals, then the owner's scripted Claude Code session asks to `git push staging HEAD:main` (held for the owner's answer).
2. The owner opens their Inbox and looks at the card.

### Expected

spec.md UC-24 and mock.html's `permission` screen: the card offers Deny, Allow once and Allow, with Later setting it aside.

### Actual

Deny and Allow once are there, and no Allow: the card says the org's policy sets no permission_grants. The step checks Allow softly and drives the rest (Later, then Allow once), which passes.

### Log

The owner daemon's log has no error for the policy save (HTTP 200).

## F-inbox-supervisors-8: a teammate's note to the owner's Claude Code session never reaches its terminal

- UC: UC-66
- journey: inbox-supervisors
- browser: chromium, webkit
- step: UC-66 [session] the member's note to the owner's Claude Code session arrives in its terminal as one delivered line tagged with the member
- evidence: app/e2e/out-real/chromium-inbox-supervisors-5/inbox-supervisors.real.ts--3e2ff-line-tagged-with-the-member-chromium/pane.txt (the session's terminal: brindle's own notices, no line from the member); the owner daemon's inbox table: the note queued as `held` (for read_messages), `noticed_at` empty
- suspected cause: the owner's daemon queues a teammate's note to a Claude Code session in pull mode (`DB.enqueue_held`, `message.queued` with `held: true`) and, with an earlier notice of unread mail outstanding, sends no new notice, so nothing about the note shows in the terminal; spec.md asks for the note itself as one delivered line tagged with the teammate
- repo: brindle
- state: open

### Steps to reproduce

1. The owner has a Claude Code session in a checkout the channel links, at its prompt.
2. The member, in that channel's Active work, uses Tell on the session and sends a note.
3. Look at the session's terminal.

### Expected

spec.md UC-66: the note arrives in the session's terminal as one delivered line tagged with the member (`@member`), and the session takes it as its next turn. mock.html's `session` screen shows that line.

### Actual

The note is posted in the channel (the member sees it) and queued on the owner's daemon for the session as held mail; the terminal shows no line from the member, and no notice of it.

### Log

The owner daemon's events: `message.queued` for the session, `sender_id` `remote:person:member`, `held: true`; no delivery after it.

## F-inbox-supervisors-9: the member's answer to a supervisor's thread question is not passed to that supervisor

- UC: UC-40
- journey: inbox-supervisors
- browser: chromium, webkit
- step: UC-40 [thread, inbox] the owner's supervisor asks the member a question in its update's thread; it waits in the member's Inbox, Open goes to the thread, and the member's answer reaches that supervisor as information and shows in the owner's thread
- evidence: app/e2e/out-real/chromium-inbox-supervisors-5/inbox-supervisors.real.ts--e1761-shows-in-the-owner-s-thread-chromium/pane.txt (the session's terminal: no answer); the owner daemon's inbox table has no row for the answer
- suspected cause: unknown. The question is posted as the session (the owner's Claude Code session, through the driver as s2's question verb would); the answer in its thread is not queued for that session on the owner's daemon at all (src/brindle/pro/chat_link.py routes answers to a session's question)
- repo: brindle
- state: open

### Steps to reproduce

1. The owner's Claude Code session posts an update in the channel, then a question to the member in that update's thread (expects an answer).
2. The member opens the question from their Inbox and answers it in the thread.
3. Look at the session's terminal and the owner daemon's queued mail for it.

### Expected

spec.md UC-40 ("answering it in the thread reaches that supervisor as information"): the answer is delivered to the session that asked, as information.

### Actual

The question waits in the member's Inbox and Open goes to the thread; the answer shows in both people's threads. Nothing is queued for the session and its terminal shows no answer.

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
- state: open

### Steps to reproduce

1. planner-bot sends the member a work request in a channel; the member has the channel open and sees the card, waiting.
2. planner-bot withdraws it (A2A CancelTask; the task is then TASK_STATE_CANCELED).
3. Watch the member's card; then leave the channel and open it again.

### Expected

spec.md UC-43: "The sender deletes its request; the card shows it was withdrawn". mock.html's `a2a` screen: the card withdrawn, with nothing left to do.

### Actual

The open card stays "submitted" (still waiting on the member) for 30 seconds. Opened again, the card shows it withdrawn (the rest of the step passes).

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
- state: open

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
- state: open

### Steps to reproduce

1. The member has a supervisor (tag `layout-…`) offered in a channel they share with the owner.
2. The owner makes a private channel linking the same repository, without the member, and sends "@member.layout-… the reader expects v2" there (typing `@member.` offers nothing, so the handle is typed out).
3. Look under the owner's message.

### Expected

spec.md UC-22: "Mentioning a supervisor whose owner is not in the channel offers the owner instead". mock.html's `channel` screen: under the message, a line saying the session's owner is not in the conversation, with Add.

### Actual

```text
Error: expect(locator).toHaveCount(expected) failed

Locator:  getByRole('log', { name: 'Messages' }).locator('li[data-notice="owner_not_member"]')
Expected: 1
Received: 0
Timeout:  30000ms

Call log:
  - Expect "toHaveCount" getByRole('log', { name: 'Messages' }).locator('li[data-notice="owner_not_member"]') with timeout 30000ms
  - waiting for getByRole('log', { name: 'Messages' }).locator('li[data-notice="owner_not_member"]')
    64 × locator resolved to 0 elements
       - unexpected value "0"
```

### Log

```text
==> server.log <==
seeded; serving http://127.0.0.1:56565
StreamableHTTP session manager started
{"_aws": {"Timestamp": 1797078952706, "CloudWatchMetrics": [{"Namespace": "Brindle/Chat", "Dimensions": [["ChatTable"]], "Metrics": [{"Name": "chat_threads_in_use", "Unit": "Count"}, {"Name": "chat_calls_waiting", "Unit": "Count"}, {"Name": "default_threads_in_use", "Unit": "Count"}, {"Name": "default_calls_waiting", "Unit": "Count"}, {"Name": "connections", "Unit": "Count"}]}]}, "ChatTable": "local", "chat_threads_in_use": 0, "chat_calls_waiting": 0, "default_threads_in_use": 0, "default_calls_waiting": 0, "connections": 2}
==> daemon-owner.log <==
brindle: snapshot read waited 0.00s, rendered in 0.01s
brindle: snapshot read waited 0.00s, rendered in 0.01s
brindle: snapshot read waited 0.00s, rendered in 0.02s
brindle: snapshot read waited 0.00s, rendered in 0.01s
daemon sweep summary at=1797078957.038 tmux_panes cpu_ms=120.1 process_cpu_ms=174.8 wall_ms=388.8 subprocesses=37 runs=37 | daemon_health cpu_ms=27.3 process_cpu_ms=27.4 wall_ms=235.0 subprocesses=0 runs=11 | codex_hook cpu_ms=25.6 process_cpu_ms=93.3 wall_ms=188.4 subprocesses=3 runs=1 | event_feed cpu_ms=24.1 process_cpu_ms=149.6 wall_ms=323.7 subprocesses=0 runs=210 | org_status cpu_ms=23.3 process_cpu_ms=74.2 wall_ms=73.3 subprocesses=0 runs=2
brindle: snapshot read waited 0.00s, rendered in 0.02s
brindle: snapshot read waited 0.00s, rendered in 0.01s
brindle: snapshot read waited 0.00s, rendered in 0.01s
brindle: snapshot read waited 0.00s, rendered in 0.01s
==> daemon-member.log <==
brindle: snapshot read waited 0.00s, rendered in 0.01s
brindle: snapshot read waited 0.00s, rendered in 0.01s
brindle: snapshot read waited 0.00s, rendered in 0.01s
brindle: snapshot read waited 0.00s, rendered in 0.01s
brindle: snapshot read waited 0.00s, rendered in 0.03s
brindle: snapshot read waited 0.00s, rendered in 0.01s
brindle: snapshot read waited 0.00s, rendered in 0.01s
daemon sweep summary at=1797078959.802 tmux_panes cpu_ms=129.7 process_cpu_ms=217.7 wall_ms=427.7 subprocesses=39 runs=39 | daemon_health cpu_ms=29.0 process_cpu_ms=29.1 wall_ms=38.4 subprocesses=0 runs=11 | codex_hook cpu_ms=28.8 process_cpu_ms=234.4 wall_ms=403.9 subprocesses=3 runs=1 | event_feed cpu_ms=23.4 process_cpu_ms=146.1 wall_ms=313.2 subprocesses=0 runs=201 | org_status cpu_ms=22.5 process_cpu_ms=76.4 wall_ms=70.8 subprocesses=0 runs=2
brindle: snapshot read waited 0.00s, rendered in 0.02s
brindle: snapshot read waited 0.00s, rendered in 0.01s
```
