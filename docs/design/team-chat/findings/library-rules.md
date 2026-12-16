# Findings: library-rules

The library-rules journey's findings (`app/e2e/real/library-rules.real.ts`), in the format of README.md.

## F-library-rules-1: The Library opens in its list, not on its board

- UC: UC-45
- journey: library-rules
- browser: chromium, webkit
- step: UC-45 [sidebar, backlog] the Library opens on its board
- evidence: traces (with screenshots) app/e2e/out-real/chromium-library-rules-1/library-rules.real.ts-UC-4-5ace1-ts-board-F-library-rules-1--chromium/trace.zip and app/e2e/out-real/webkit-library-rules-1/library-rules.real.ts-UC-4-5ace1-ts-board-F-library-rules-1--webkit/trace.zip
- suspected cause: app/src/screens/Knowledge/DocsView.tsx readLayout: the layout comes from localStorage and defaults to "list", so a person who never picked Board gets the list
- repo: brindle
- state: fixed
- fix: readLayout's default is the board (List only once the person picks it), and the Library opened from a
  channel or for a card is its board

### Steps to reproduce

1. `uv run python scripts/team_chat_browser_journey.py --journey library-rules --browser chromium --keep`, part 1.
2. As the member, with a fresh browser profile, press **Library** at the foot of the sidebar.

### Expected

spec.md UC-45: "**Library** from the sidebar or the channel header opens the board". mock.html's
`backlog` screen is the board: five columns, Drafting to Shipped.

### Actual

The Library opens with `data-layout="list"` on `docs`: the list of plans, not the board. The board shows
only after the person picks **Board** in the View switch.

```text
Error: expect(locator).toHaveAttribute(expected) failed
Locator: getByTestId('docs')
Expected: "board"
Received: "list"
```

### Log

Nothing in the server's or the daemons' logs: the layout is the app's own choice.

## F-library-rules-2: The channel header has no Library entry

- UC: UC-45
- journey: library-rules
- browser: chromium, webkit
- step: UC-45 [channel, backlog] the channel header's Library entry opens the board
- evidence: traces (with screenshots) app/e2e/out-real/chromium-library-rules-1/library-rules.real.ts-UC-4-f89a0-he-board-F-library-rules-2--chromium/trace.zip and app/e2e/out-real/webkit-library-rules-1/library-rules.real.ts-UC-4-f89a0-he-board-F-library-rules-2--webkit/trace.zip
- suspected cause: app/src/screens/Chat/ChannelHeader.tsx: the header renders no Library entry (only the sidebar foot's Library button opens it)
- repo: brindle
- state: fixed
- fix: the channel header has a Library entry (ChannelView's header slots), which opens the board in that
  channel's order and names the channel

### Steps to reproduce

1. The journey's part 1: the owner's channel, linked to github.com/acme/search, the member in it.
2. As the member, open the channel.

### Expected

spec.md UC-45: "**Library** from the sidebar or the channel header opens the board"; mock.html's channel
header carries the Library entry.

### Actual

`channel-header` has no button or link named Library.

```text
Error: expect(locator).toBeVisible() failed
Locator: getByTestId('channel-header').getByRole('button', { name: /Library/ })
Error: element(s) not found
```

### Log

Nothing in the logs: a missing control.

## F-library-rules-3: An Active work row never names the plan its session builds

- UC: UC-17
- journey: library-rules
- browser: chromium, webkit
- step: UC-17 [active-work, backlog] a row whose session builds a plan names the plan, and the name opens its card on the board
- evidence: traces (with screenshots) app/e2e/out-real/chromium-library-rules-2/library-rules.real.ts-UC-1-d296d-he-board-F-library-rules-3--chromium/trace.zip and app/e2e/out-real/webkit-library-rules-2/library-rules.real.ts-UC-1-d296d-he-board-F-library-rules-3--webkit/trace.zip
- suspected cause: src/brindle/pro/session_log.py status_body never sends `plan`, so no row has one to name; and app/src/screens/Chat/ActiveWork.tsx's plan link navigates to the Library's Building stage with no card and no channel
- repo: brindle
- state: fixed
- fix: session_log.status_body sends `plan`, the Library document of the session's newest live shared plan
  (`plan_of`), and the uploader sends a status again when it changes; the daemon's GET work adds the plan's
  `plan_title` (the local plan's, else the Library's as the person may read it); the row's name opens
  `planCardRoute` (the channel's board, the card focused)

### Steps to reproduce

1. The journey's part 2: the owner's supervisor session in github.com/acme/search, which proposed a plan
   that is shared and approved (the driver's `library-rules/plan`).
2. As the member, open the channel's Active work.

### Expected

spec.md UC-17: "A row whose session builds a plan names the plan, and the name opens its card on the
Library board". mock.html's `active-work` row shows "· builds <plan>".

### Actual

The session's row shows its repository, tag, branch and state, but no `work-plan` part: the status the
owner's daemon uploads names no plan.

```text
Error: expect(locator).toContainText(expected) failed
Locator: getByTestId('active-work').locator('[data-testid="work-row"][data-session="journey_…"]').getByTestId('work-plan')
Expected substring: "Cache the index …"
Error: element(s) not found
```

### Log

The owner's daemon uploads the session's status without error; the status has no `plan` field.

## F-library-rules-4: A Building card never names the session building it

- UC: UC-51
- journey: library-rules
- browser: chromium, webkit
- step: UC-51 [backlog, active-work] a card in Building names the session building it, and the name opens its row in Active work
- evidence: traces (with screenshots) app/e2e/out-real/chromium-library-rules-4/library-rules.real.ts-UC-5-214fe-ive-work-F-library-rules-4--chromium/trace.zip and app/e2e/out-real/webkit-library-rules-4/library-rules.real.ts-UC-5-214fe-ive-work-F-library-rules-4--webkit/trace.zip
- suspected cause: app/src/screens/Knowledge/DocsView.tsx never passes `builders` to LibraryBoard, and no route sets the board's `conv` (planCardRoute, which would, has no caller); the session status also names no plan (F-library-rules-3), so nothing could match a card to its session
- repo: brindle
- state: fixed
- fix: the board always has a channel when the person is in one that links a repository (F-library-rules-5's
  fix), so it reads that channel's Active work for its builders, and the status names the plan
  (F-library-rules-3's); the builder's link opens Active work on the session's row (the chat route's `work`)

### Steps to reproduce

1. The journey's part 4: the owner's session proposed a plan, shared, approved, and its build claimed by the
   owner on the server (the driver's `library-rules/plan` with stage building).
2. As the member, open the Library's board.

### Expected

spec.md UC-51: "A card in Building names the session building it; the name opens that session's row in
Active work". mock.html's `backlog` Building card carries "Built by <tag>".

### Actual

The plan's card is in Building, with no `card-builder` button.

```text
Error: expect(locator).toBeVisible() failed
Locator: ...section[data-column="building"]...getByTestId('card-builder')
Error: element(s) not found
```

### Log

Nothing in the logs: the board is given no builders.

## F-library-rules-5: The board opened from the Library has no channel order: no arrows, no drag, no refusal

- UC: UC-46, UC-47, UC-52
- journey: library-rules
- browser: chromium, webkit
- step: UC-46, UC-52 [backlog] a card's arrows move it to the top of Approved; the order stays after reload and the member sees it with who changed it
- evidence: traces (with screenshots) app/e2e/out-real/chromium-library-rules-4/library-rules.real.ts-UC-4-ab1cd-anged-it-F-library-rules-5--chromium/trace.zip and app/e2e/out-real/webkit-library-rules-4/library-rules.real.ts-UC-4-ab1cd-anged-it-F-library-rules-5--webkit/trace.zip; UC-47's: app/e2e/out-real/chromium-library-rules-4/library-rules.real.ts-UC-4-e048c-lanation-F-library-rules-5--chromium/trace.zip and app/e2e/out-real/webkit-library-rules-4/library-rules.real.ts-UC-4-e048c-lanation-F-library-rules-5--webkit/trace.zip
- suspected cause: app/src/screens/Knowledge/DocsView.tsx gives LibraryBoard an order only when the route names a channel (`conv`), and no navigation sets it: the sidebar's Library, the rail and Active work's Library link all open the Library with no `conv`, and planCardRoute, which sets it, has no caller
- repo: brindle
- state: fixed
- fix: the board shows a channel's order: the one it was opened from (the header, Active work), else the last
  channel opened on this device that links the Library's repository, else the first in the sidebar that does
  (libraryStages.boardChannels/boardChannel); it names the channel, with a switcher of those channels, and has
  no order with none (nor with no repository)

### Steps to reproduce

1. The journey's part 4: two plans shared and approved in the channel.
2. As the owner, open the Library's board; on the second approved card, look for its arrows.
3. Drag a Drafting card to Approved.

### Expected

spec.md UC-46: "Drag a card up or down within its column, or use its arrows from the keyboard; the order
stays after reload and every member of the channel sees it with who changed it". UC-47: "Dragging a card
to another column is refused with an explanation". UC-52's step two moves the nightly check to the top of
Approved. mock.html's `backlog` has each card's arrows and the order note.

### Actual

No card has "Move <title> up/down" arrows, so the order can't be changed. Dragging a card to another column
does nothing: no `board-order-note` explains it (the step "UC-47 [backlog] dragging a card to another column
is refused with an explanation" fails on the same cause).

```text
Error: expect(locator).toBeVisible() failed
Locator: ...getByRole('button', { name: 'Move <title> up' })
Error: element(s) not found
```

### Log

Nothing in the logs: the board asks for no order.

## F-library-rules-6: Each Library open costs 70 to 90 server calls; a second open in a minute turns approved plans into Drafts

- UC: UC-45
- journey: library-rules
- browser: chromium, webkit
- step: UC-45 [backlog] the Library opened four times in a minute still shows a shared, approved plan in Approved on its board
- evidence: traces (with screenshots) app/e2e/out-real/chromium-library-rules-5/library-rules.real.ts-UC-4-c15c0-ts-board-F-library-rules-6--chromium/trace.zip and app/e2e/out-real/webkit-library-rules-5/library-rules.real.ts-UC-4-c15c0-ts-board-F-library-rules-6--webkit/trace.zip
- suspected cause: app/src/screens/Knowledge/DocsView.tsx and app/src/components/LibraryRail.tsx ask the daemon for `/v1/analysis-docs`, `/v1/library/folders` and `/v1/analysis-docs/scopes` several times for one open, and the daemon answers each by asking the server once per scope (src/brindle/daemon/routes_actions.py docs_everywhere, src/brindle/pro/library_folders.py list_all), each after its own GET /analysis-docs/scopes. Then, when a listing fails, src/brindle/daemon/routes_read.py `_local_plan_drafts` lists the person's shared plans from this Mac as `draft` rows, so the board shows them in Drafting instead of an error or the last list it had
- repo: brindle
- state: fixed
- fix: the Library's rail and its list or board share each read still in flight (app/src/api/libraryReads.ts),
  so one open reads the designs, the folders and each design's record once; the daemon keeps the person's
  scopes for 30 s (routes_actions.docs_scopes); a listing the server refuses for now (429, 5xx) answers
  with its last list, or that refusal with none kept, never this Mac's Drafts in place of shared plans (one
  scope refused for now fails the listing rather than dropping its docs); every library-rules part runs at
  the server's own limits

### Steps to reproduce

1. The journey's part 5 (the server's own limits; parts 1 to 4 run with five times them, so their steps
   test their own use cases): a plan the owner's session proposed, shared with the organization and
   approved.
2. As the owner, open the Library from the Inbox and pick Board; go back to the Inbox; four times within a
   minute.

### Expected

spec.md UC-45: "**Library** from the sidebar or the channel header opens the board", each time, with the
plan in Approved (mock.html's `backlog`). Opening a screen a few times a minute is ordinary use.

### Actual

One Library open makes 70 to 90 signed-in server calls in about two seconds, for the person. Counted with
a log of every server request over a run of the journey's part 2: the owner's app made about 20 calls from
its start to the Inbox, then 86 in the 3 s of its first Library open, 18 of them GET /analysis-docs/scopes,
with GET /analysis-docs and GET /analysis-folders several times over each. The server allows a person 120
Library reads a minute (backend/pro_api/routes.py LIMITS `analysis_user`, keyed on the user, so all their
devices share it: every /analysis-docs request is a KMS decrypt), and 120 signed-in calls a minute from one
address (`bearer_ip`). So a person who opens the Library twice in a minute is refused (HTTP 429), as is one
who opens it, then the Team rules entry of its rail, which lists again. In parts 2 to 4 the owner's busiest
minute was 130 to 165 calls. In a run of part 3 with `bearer_ip` raised to 600, the owner made 212 calls in
its busiest minute and was refused from 14 s in, on the Library reads alone (`analysis_user`): GET
/analysis-docs/scopes, /analysis-docs/{id}, /analysis-docs/{id}/design, /me/inbox. For the rest
of the minute the board shows the shared, approved plans as **Draft** cards in Drafting, and the owner's
other calls are refused too (the session uploader's PUT chat/sessions, so Active work lags and its read of
the channel's work fails; the plan reads; the Inbox).

```text
Error: expect(locator).toHaveCount(expected) failed
Locator: getByTestId('library-board').locator('section[data-column="approved"]').locator('[data-card]').filter({ hasText: 'Index cleanup …' })
Expected: 1
Received: 0
```

### Log

The server answers the owner's GET /analysis-docs, /analysis-docs/scopes, /analysis-docs/{id}/design and
/me/inbox with HTTP 429 `rate_limited`; the daemon's Library listing then falls back to this Mac's plans.

## F-library-rules-7: An access request never reaches an owner who is in two Team organizations

- UC: UC-36
- journey: library-rules
- browser: chromium, webkit
- step: UC-36 [library-link] a member who may not read the linked plan sees its title and kind and asks for access; the request is in the owner's Inbox
- evidence: traces (with screenshots) app/e2e/out-real/chromium-library-rules-3/library-rules.real.ts-UC-3-e985c--s-Inbox-F-library-rules-7--chromium/trace.zip and app/e2e/out-real/webkit-library-rules-3/library-rules.real.ts-UC-3-e985c--s-Inbox-F-library-rules-7--webkit/trace.zip
- suspected cause: pawdelta-web backend/pro_api/analysis_designs.py request_access opens the design with `_open` (editing._open), which needs the caller to read it, so a person who may not read the plan gets 404 `not_found`: exactly the person Ask for access is offered to. The app hides it: app/src/screens/Chat/MessageAttachments.tsx sets "Asked" before the request and puts "Ask for access" back when it fails, with no message
- repo: both
- state: fixed
- fix: the server takes the request and shows it in the owner's Inbox (pawdelta-web session-4,
  team-chat/fix-server-last), and the daemon takes its short reply instead of failing on it (shared_reader;
  tests/test_recipient_access.py test_asking_for_a_design_you_may_not_read_succeeds). An owner in two Team
  organizations gets the request too (session-4 94b0666, tests/test_brindle_access_requests.py). Confirmed by part 3
  passing in chromium and webkit on 2026-12-14

### Steps to reproduce

1. The journey's part 3: the owner, who owns two Team organizations, links a plan shared with one into a channel
   message, then takes the organization's share off (the driver's `library-rules/unshare`).
2. As the member, open the channel: the message's Library card shows the plan's title and kind, no Open,
   and **Ask for access**. Press it.
3. As the owner, open the Inbox.

### Expected

spec.md UC-36: "a member without access sees its title and kind and 'ask for access'"; spec.md 5.8: Ask for
access is the existing Library request (`request_access`, role `comment`), and "the author's Inbox row is
the existing `access_requested`". The member's card keeps saying Asked; the owner's Inbox has the request.

### Actual

The daemon's POST /v1/shared-designs/{doc}/access-requests (`{"role":"comment"}`) is answered 404, as the
server answered it: `{"code":"not_found","message":"The Library couldn't find what you requested."}`. The
member's card shows Asked for a moment and then **Ask for access** again; the owner's Inbox has no
`access_requested` row. (Before this step checked the owner's side, it passed in Chromium only because its
check of "Asked" ran before the 404 came back.)

```text
Error: expect(locator).toBeDisabled() failed
Locator: getByRole('log', { name: 'Messages' }).getByTestId('message-row').filter({ hasText: 'the ledger plan …' }).getByTestId('chat-library-card').getByRole('button', { name: 'Asked' })
Error: element(s) not found
```

### Log

Nothing in the member daemon's log (a refusal it passes on); the page's network shows the POST answered 404.

## F-library-rules-8: Team rules sometimes can't be loaded: two reads at once collide on the daemon's cache file

- UC: UC-55, UC-54, UC-88, UC-85
- journey: library-rules
- browser: chromium, webkit
- step: UC-55 [backlog] Team rules read in several of the owner's windows at once answers every one of them
- evidence: traces (with screenshots) app/e2e/out-real/chromium-library-rules-6/library-rules.real.ts-UC-5-3ee45--of-them-F-library-rules-8--chromium/trace.zip and app/e2e/out-real/webkit-library-rules-6/library-rules.real.ts-UC-5-3ee45--of-them-F-library-rules-8--webkit/trace.zip; the final WebKit run pressed Try again 7 times in the other rules steps, Chromium none
- suspected cause: src/brindle/pro/_files.py write_private names its temp file `.<name>.<pid>.tmp`, the same for every thread of the daemon; GET /v1/chat/rules (src/brindle/daemon/routes_chat.py chat_rules) runs in a worker thread and calls org_profiles.fetch_library, which saves the library with save_cached -> write_private, so two reads at once unlink, create (O_EXCL) and replace the same temp file: one fails with FileExistsError or FileNotFoundError and is answered 500. The temp name must be unique per write. And app/src/screens/Knowledge/TeamRules.tsx sends two GET /v1/chat/rules for one open (the same family of repeated reads as F-library-rules-6); the screen keeps only the later answer, so it shows "Team rules couldn't be loaded" whenever the later read is the one that failed
- repo: brindle
- state: fixed

### Steps to reproduce

1. The journey's part 6: 20 GET /v1/chat/rules to the owner's daemon, let go together (the driver's
   `library-rules/rules-at-once`), as from a person's few windows; one open of Team rules already sends two.
   A browser page can't send them: it sends at most six to one host at a time, and twenty from a Chromium
   page all came back 200.
2. Or, in WebKit, open Team rules from the Library's rail a few times: some opens show the failed alert.

### Expected

spec.md UC-55: the team's rules in the Library's Team rules entry, every time it opens; a read never fails
because another read runs at the same time.

### Actual

Some of the reads are answered 500, and an open of Team rules whose later read failed shows "Team rules
couldn't be loaded" with Try again. In one WebKit run three steps hit it (UC-55's edit, UC-54/88's Open Team
rules, UC-85's rules); in Chromium the same steps passed. The journey's other rules steps press Try again
once when the failed alert shows, and log each press as `F-library-rules-8: pressed Try again ...`.

```text
Error: expect(locator).toHaveAttribute(expected) failed
Locator:  getByTestId('team-rules')
Expected: "loaded"
Received: "failed"
```

### Log

daemon-owner.log, for each failed read:

```text
daemon action /v1/chat/rules failed
  File "src/brindle/pro/org_profiles.py", line 268, in fetch_library
    save_cached(lib)
  File "src/brindle/pro/_files.py", line 55, in write_private
    fd = private_file.create(tmp)
FileExistsError: [Errno 17] File exists: '<run>/owner/pro/profiles-<org>/.library.json.<pid>.tmp'
```

and, for others, `FileNotFoundError: [Errno 2] No such file or directory: '.../.library.json.<pid>.tmp' ->
'.../library.json'` from `private_file.replace(tmp, path)`.

## F-library-rules-9: Each plan shared costs its owner's device about 40 server calls within a second; a few shares a minute reach the limit

- UC: UC-38, UC-48, UC-49, UC-50
- journey: library-rules
- browser: chromium
- step: UC-48 [backlog, channel] Ask a teammate on an approved card sends the member a request to take the plan; the member accepts and the answer comes back to the owner (and UC-49, UC-50: each sets up a shared plan)
- evidence: a measuring run of part 3 (Chromium, the server's real limits) logging every rate-limit check with its route and caller: the owner device made 121 signed-in calls in 46 s, all with one token (its daemon's), 80 of them in the 5 s after two plans were shared about a second apart; the server then refused the third plan's sign-off and the fourth's share (`bearer_ip`, 429). Before the split, run 2 failed UC-48 and UC-49 (Chromium) on the driver's sign-off and share, and UC-50 on its release
- suspected cause: about 0.4 s after a share, the owner's daemon and open screens answer it with: the Library's listing three times (one per scope: the plan events reach the rail and the board, and the Library re-reads); a channel message and the channel's events, people and members reads; and, for every Library card in the channel's messages, GET /v1/chat/library/{doc}/links, which costs the daemon the server's links, the doc and its design (about 10 of each across two shares). app/src/screens/Chat/MessageAttachments.tsx `Library` reads its links in an effect keyed on `shown`, the message's link object, which is a new object at each render of the message list, so every re-render of the channel (each event) reads every card again. Suggested cut: key that read on the card's doc id (and an event naming that doc), share it across cards of the same doc as libraryReads.shared does, and let the daemon keep a link's answer briefly as it keeps the scopes (F-library-rules-6)
- repo: brindle
- state: open

### Steps to reproduce

1. The journey's part 3 before the split (UC-38, UC-36, UC-48, UC-49 in one part): the driver shares four
   plans within a minute through the owner's daemon, while the owner's screen has the channel open with
   Library cards in it.
2. Log the server's rate-limit checks (route and caller) and count the owner device's calls.

### Expected

A person who shares a few plans in a minute stays well under the server's 120 signed-in calls a minute for
their device: a share costs a few calls, and the screens read each card once.

### Actual

Each share is followed by about 40 of the owner device's calls within a second, mostly the channel's Library
cards reading their links, doc and design again; with the channel and Library open, four shares in a minute
spend the device's 120 and the next share or sign-off is refused (429). The journey now sets up each such
plan in a part of its own (parts 7, 8, 9), which hides this, so it is recorded here.

```text
refused: bearer_ip POST /api/brindle/v1/analysis-docs/*/design/sign-offs   (+44.6 s)
refused: bearer_ip POST /api/brindle/v1/analysis-docs                       (+46.7 s)
busiest 5 s: 80 calls — 12 GET analysis-docs, 12 GET analysis-docs/*/design, 11 GET analysis-docs/*,
10 GET chat/library/*/links, 8 GET chat/people, 4 GET chat/conversations/*/members, ...
```

### Link card fix

Chat cards now read links by document ID and share an in-flight read for the same document and
daemon client. Rebuilding channel messages no longer makes mounted cards reread their links.
The regression in `LibraryCard.test.tsx` measured four reads for two cards followed by a message
rebuild before the fix and one read afterward. A change to the linked plan refreshes its mounted
cards together, using a new read even when the previous one is still in flight. The refresh
regression verifies that an unrelated card keeps its result and that the older response cannot
overwrite the new stage. All 37 Chat unit tests passed. The end-to-end call count and rate-limit
outcome still need a browser journey.

Measured after it (2026-12-14, part 3 with parts 7 to 9 folded back into it, the server's real limits):
still refused. UC-48 failed in Chromium and WebKit and UC-50 in WebKit, the driver's plan sync answered
429 `rate_limited`. Partly fixed: the calls a share causes besides the link cards' still need cutting.

### Daemon call count for one share

Pressing **Share** for a team in the mounted plan reader, with the Library rail, list, and an
existing channel message's Library card on screen, cost
**18 server calls with a delayed access sync and 10 after the fix**. Holding the sync open past the
Library's 400 ms refresh window exposed three three-scope listings across the rail and list. The
Share panel now requests access in the first share response. The reader can follow intermediate
plan changes as the daemon pulls and sends comments. The Library gets one filing after that sync
settles, including when the share committed but the sync failed. Later syncs still announce new changes.
The rail and list share one refresh timer so they can join the same listing request.
The ten calls are the two share writes, three
reads for the panel's access sync, three scope listings, and the newly shared plan's detail and
work items. The existing plan and the folder lists needed no refresh.

`LibraryList.test.tsx` presses Share, advances the fake clock through the refresh window while
the access sync is pending, releases the sync, waits through the next window, and checks
every daemon request against `shareRequests.test.json`. `test_mounted_library_share_budget` runs
that sequence through the real daemon handlers and counts requests at the fake server transport.
Closing the panel while the share is pending keeps the same upstream budget. The reader joins
the bundled sync, and the closed panel skips its local invite read and link refreshes. A daemon
regression blocks an outgoing comment after a teammate's comment has been pulled and verifies
that the Library receives its single filing only after the send completes.

`test_share_with_channel_and_library_open` counted **15 server calls on base and 10 after the fix**.
This separate channel workload replays a share with the directory and scopes already loaded. Its ten calls
are two writes to create and share the plan, two calls to post and fetch the channel message, three
scope listings, one board detail, and two calls for the linked card (back-links and document detail).
The card takes its current stage from the detail's design. The daemon shares the open channel's
people and member reads for up to 30 seconds and drops those answers on membership or profile changes.

The rail and board also skip unchanged records when a plan event names another document. The
jsdom regression checks both records are refreshed after an unidentified change and only the
affected record after a named change. The daemon count replays the reads against a fake server;
the multi-share browser journey with the real rate limit is still pending.
