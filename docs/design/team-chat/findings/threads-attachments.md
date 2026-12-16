# Findings: threads-attachments

What `app/e2e/real/threads-attachments.real.ts` finds; the format is in `README.md`.

## F-threads-attachments-1: a reply in a followed thread reaches the follower's machine only with its 30-second feed read, not as it happens

- UC: UC-14
- journey: threads-attachments
- browser: chromium, webkit
- step: UC-14 [inbox] a reply in a followed thread reaches the follower's machine as it happens (a person event of kind inbox, as a mention does), so it is on their Inbox at once
- evidence: screenshots app/e2e/out-real/chromium-threads-attachments/threads-attachments.real.t-d5c6d-ce-F-threads-attachments-1--chromium/owner.png and member.png (the step's folder; each run writes them again); run with --keep for the run folder
- suspected cause: pawdelta-web backend/pro_api/chat.py `_after_send`: the `bump` for a thread follower (INBOX_REPLY), like the one for a direct conversation (INBOX_DIRECT), writes the Inbox row through `_inbox_row` but appends no `inbox` person event; only `_bump_mentions` does. The machine then has the row only when `inbox_team.poll` next reads `/me/inbox` (src/brindle/daemon/lifecycle.py `_poll_review_queue`, every SHARED_DOCS_EVERY = 30 s)
- repo: pawdelta-web
- state: fixed (the server batch writes the `inbox` person event for a followed thread's reply; the daemon reads the feed on it)

### Steps to reproduce

1. The owner writes a message in a channel with the member; the member replies to it in its thread (the owner, who started the thread, follows it).
2. Read the owner's person log (`GET /orgs/<org>/chat/me/events`) and the owner's daemon `GET /v1/inbox` right away.

### Expected

spec.md 5.9: Inbox rows "arrive as person events of kind `inbox`", so the owner's machine is told at once and the row is on the Inbox under "Threads you follow" (UC-14; mock.html `inbox`), as a mention's row is.

### Actual

The server's feed (`GET /me/inbox`) has the owner's `thread_reply` row at once, but the person log has no `inbox` event for its key (`chat-thread:<conv>:<root>`). The owner's daemon `/v1/inbox` is `[]` until its next 30-second read, then has the row. The step fails on `expect.poll(person-events).toContain("chat-thread:<conv>:<root>")`.

### Log

Nothing in the server or daemon logs: no error, only the missing event.

## F-threads-attachments-2: the search bar has no filters for channel, sender, date or thread

- UC: UC-15
- journey: threads-attachments
- browser: chromium, webkit
- step: UC-15 [search] the search bar has filters for channel, sender, date and thread beside its scope choice
- evidence: screenshots app/e2e/out-real/chromium-threads-attachments/threads-attachments.real.t-bdf2a-ce-F-threads-attachments-2--chromium/member.png (the step's folder; each run writes them again)
- suspected cause: app/src/screens/Chat/SearchBar.tsx renders only the search box and the scope select ("Where to search"); the daemon's `/v1/chat/search` already takes `sender`, but nothing on screen sets it, and there is no channel, date or thread filter
- repo: brindle
- state: fixed

### Steps to reproduce

1. Open any channel and click Search in its header.

### Expected

spec.md UC-15: "a bar: live results from the device's cache, filters for channel, sender, date and thread, a scope choice, and jump to the message" (mock.html `search`).

### Actual

The bar has the search box, the scope choice and Close; no control for channel, sender, date or thread. The step's first error: `getByTestId('search-bar').getByLabel(/channel/i).or(...getByRole('button', { name: /channel/i })).first()` not found.

### Log

None: nothing failed on the daemon or server.

## F-threads-attachments-3: at the default level the Inbox leaves out every reply in a followed thread

- UC: UC-14
- journey: threads-attachments
- browser: chromium, webkit
- step: UC-14 [inbox, thread] at the default level (direct messages, mentions and @here), a reply in a thread the owner started is under their Threads you follow, as the mock-up's Inbox shows
- evidence: screenshots app/e2e/out-real/chromium-threads-attachments/threads-attachments.real.t-58567-ws-F-threads-attachments-3--chromium/owner.png (the step's folder; each run writes them again)
- suspected cause: app/src/screens/Inbox/queue.ts `chatShown`: `if (prefs.notify === "mentions" || prefs.notify === "nothing") return item.kind !== "chat_thread_reply"`, applied to the Inbox's rows (`rowsOf`), not only to notifications; the server's default level is `mentions` (pawdelta-web backend/pro_api/chat.py NOTIFY_DEFAULT), so by default no followed-thread row is ever listed
- repo: brindle
- state: fixed (`chatShown` no longer filters by level; the level still decides notifications in `chatNotifies`; app/src/screens/Inbox/queue.test.ts)

### Steps to reproduce

1. A person on the default level ("Direct messages, mentions and @here", Settings › Notifications) starts a thread; someone replies in it.
2. Wait for the machine's next read of the feed (30 s); open the Inbox.

### Expected

spec.md UC-14: "A thread the person posted in or was mentioned in is listed under 'Threads you follow' in the Inbox and opens from there". mock.html `notifications` has the default level checked and mock.html `inbox` lists "Threads you follow" rows. server.md (pawdelta-web) says the client applies the default level to notifications, and the app's own help for "Nothing" says "The Inbox still lists what is for you".

### Actual

The owner's daemon `/v1/inbox` has the `chat_thread_reply` row (read: false), but the Inbox says "All clear" with no "Threads you follow" group. With "Everything for you" chosen, the same row is listed (the journey's first UC-14 step passes that way).

### Log

None: the daemon has the row; the app drops it.

## F-threads-attachments-4: a person's attachment whose secrets were masked does not say so, on the sender's screen or the member's

- UC: UC-37
- journey: threads-attachments
- browser: chromium, webkit
- step: UC-37 [attachment] a file whose secrets were masked says so on its card, on the sender's screen and the member's
- evidence: screenshots app/e2e/out-real/chromium-threads-attachments/threads-attachments.real.t-989c6--s-F-threads-attachments-4--chromium/owner.png and member.png (the step's folder; each run writes them again)
- suspected cause: the card's "secrets masked" note (app/src/screens/Chat/MessageAttachments.tsx, `file.masked`) reads a flag only the composer's staged ChatFileDTO has (src/brindle/daemon/routes_chat.py `stage_file`). A sent message's files come back from the server as `{"id", "name", "size", "type"}` (server.md's Message), with no masked flag, and a person's send, unlike a supervisor's (`chat_verbs._attach`), adds no "(…: secrets were masked before upload)" line to the text. Either the file row or the message has to carry it
- repo: both
- state: fixed

### Steps to reproduce

1. In a channel with the member, the owner attaches a text file holding a token (`token=ghp_…`) and sends a message with it.
2. Look at the message's file card on the owner's screen and on the member's.

### Expected

spec.md section 5.16 step 5 and "A person's own attachment is not asked about; it is masked the same way": if masking changed the file, the message says so. mock.html `attachment`'s file card reads "48 KB · secrets masked".

### Actual

The download has the token masked (the UC-37 step before this one checks that), but neither screen says so: the card shows the name and size only, and the message has no note.

### Log

None: the masking itself works.

## F-threads-attachments-5: a supervisor's file with no saved rule is never put to its owner: no card, and it is never posted

- UC: UC-82
- journey: threads-attachments
- browser: chromium, webkit
- step: UC-82 [attachment, inbox] a supervisor's file with no saved rule waits for its owner: a card on the owner's Inbox names it, nothing reaches the member before Allow once, then the file posts masked
- evidence: screenshots app/e2e/out-real/chromium-threads-attachments/threads-attachments.real.t-e0f45-ed-F-threads-attachments-5--chromium/owner.png and member.png (the step's folder; each run writes them again); run with --keep for the run folder: the owner daemon's `permission_requests` table stays empty
- suspected cause: src/brindle/chat_verbs.py `post_files` asks on a thread of the daemon's own (`_background(ask)`, from the verb route daemon/holds.py `chat_verb`), and `agents._hold_for_app` registers the hold through the daemon's hold route (`Holder.register`, `POST /v1/holds`), which accepts only a caller descending from the agent's pane (`peer.caller_agents`). The daemon's own pid never does, so the route answers 403, `register` reads that as "no daemon to answer through", and `_hold_for_app` records then drops the request and only marks the agent waiting: no card, no answer, nothing posted
- repo: brindle
- state: fixed

### Steps to reproduce

1. A supervisor session of the owner's, its repository linked to a channel with the member (so it is offered), calls `team_post_message` with a file from its worktree; no rule allows that file. The call answers "Waiting for your owner to allow …" (the journey's step before this one checks that).
2. Open the owner's Inbox.

### Expected

spec.md section 5.16 (a supervisor's file): with no saved Allow, "the owner is asked on the existing permission card, and nothing is uploaded or queued until they allow every file"; on Allow once the file is masked and posted (UC-82; mock.html `attachment`).

### Actual

No permission card names the file on the owner's Inbox, the owner daemon has no permission request for it, and the file never reaches the channel.

### Log

The owner daemon's log has no error; the hold route's 403 is not logged.
