# Findings: inbox-supervisors

The inbox-supervisors journey's findings (`app/e2e/real/inbox-supervisors.real.ts`), in the format of README.md.

## F-inbox-supervisors-1: the mention picker shows no Read / Tell / Direct explanation

- UC: UC-20
- journey: inbox-supervisors
- browser: chromium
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
- browser: chromium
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
- browser: chromium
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
- browser: chromium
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
- browser: chromium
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
