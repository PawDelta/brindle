# Team chat: specification (brindle half)

The code-level design of team chat in brindle: the daemon and the desktop app. The design itself
is in the team-chat plan, which is kept private and is not copied here. The server half, with
every route, payload and table, is `docs/design/team-chat/server.md` in pawdelta-web (card d1).
The interface reference is the clickable mock-up beside this file, `mock.html`, which
`check_team_chat.py` checks. Decisions taken while writing this are in `decisions.md`, and the
dependency check is in `preflight.md`.

**Status.** Part a of card d2: use cases, the client reuse map, file lists, shared-file order,
deletions and sizes. The contracts are part b; their section at the end is empty until then.

**Cards** (brindle only; the server cards f1, f2, s1, l1, r1, a1, a2 and b1 are in server.md).

| Card | Phase | Builds | After |
|---|---|---|---|
| f3 | 1 | Daemon chat link: thin events, fetch by sequence, local cache, outbox, device id, cache deletion on removal | d1, d2, f1, f2 |
| c1 | 2 | Daemon chat routes; app: sidebar groups, channel and thread views, composer, create channel, Members, search | f3 |
| c2 | 2 | Inbox rows and filter, unread marks, mention picker, non-member prompt, mute, pause, notifications, badge | c1 |
| s2 | 3 | Into a supervisor, typed messages, seven local verbs, session upload, private switch, permission events | s1, c2 |
| s3 | 3 | App: Active work, supervisor chip, Tell, Check status, Told-by card, read-only transcript, tag rename | s2 |
| l2 | 4 | Library card, masked attachments, ask for access, a supervisor's attachment, shared decisions, ask a teammate | l1, c2 |
| r2 | 5 | Team rules in the Library, suggestion card, rules index push, chat switches, board order and links | r1, c2 |
| a3 | A | App: outside agents and their grants, the work-request card and page, the restricted session | a2, c2 |
| b2 | B | App: Slack card, link per channel, linked mark, "via Slack" tag | b1, c2 |
| z1 | Final | Every use case run once against the real server code, the report, the stub checker, the full suite | s3, l2, r2, a3, b2 |

Work requests are an ordinary feature, off by default behind an organization setting (the
person's decision; see decisions.md).

---

## 1. Use cases

Each use case names the mock-up screen it corresponds to (a `data-screen` value in `mock.html`,
or a `data-view` where the screen has no `data-screen`), the card that builds it (first) and any
card it also needs. The final report (z1) states every place a built screen differs from the
mock-up and why.

### 1.1 Journeys

Use cases that need the same expensive setup are run together as one journey, each use case a
checkpoint. Cheap cases run on their own.

| Journey | Setup | Checkpoints |
|---|---|---|
| **J1. Two members, one channel** | pawdelta-web's server code run locally from brindle with its local store and adapters, seeded with two members of one team org (David, Maya) and a third person outside the channel (Jon); two daemons from this checkout with their own `BRINDLE_HOME` and the run's key pinned in-process (the `scripts/live_two_daemons.py` pattern); the app built and opened against David's daemon | UC-01 to UC-06, UC-10 to UC-15, UC-22, UC-26 to UC-29, UC-33, UC-35, UC-60 to UC-62, UC-80, UC-87, UC-89 |
| **J2. Supervisors in a channel** | J1, plus one repository linked to `# search`, a native session on each daemon on the local Ollama model (the drawn view), one Claude Code session on David's daemon (the terminal form), and one shared plan in Building by Maya's session | UC-16 to UC-21, UC-23 to UC-25, UC-30, UC-32, UC-39, UC-40, UC-53, UC-65 to UC-67, UC-69 to UC-71, UC-86, UC-90 |
| **J3. Library, files and rules** | J2, plus shared plans in each of Drafting, In review and Approved, and the server's local file storage | UC-36 to UC-38, UC-45 to UC-52, UC-54, UC-55, UC-82, UC-88 |
| **J4. Outside agent** | J1, plus a fake outside agent (a stand-in for an outside system, as the plan allows) registered with grants, with work requests switched on for the org | UC-31, UC-41 to UC-44, UC-68, UC-81, UC-84, UC-85, UC-91 |
| **J5. Slack** | J1, plus a fake Slack workspace | UC-63, UC-64 |
| **J6. Organization admin** | J1, with David as the org's admin | UC-34, UC-92 |
| **Cheap** | No server: the app over the fake daemon (Playwright) or component tests | UC-83; and the screen half of UC-80 and UC-89 |

The journeys are driven by one script modelled on `scripts/live_two_daemons.py`
(`scripts/team_chat_e2e.py`, one section per journey; see section 3). Each phase's last card adds
its checkpoints and runs them.

### 1.2 Foundation (no screen)

| UC | Use case | Screen | Card | Journey |
|---|---|---|---|---|
| UC-01 | A message sent from David's daemon reaches Maya's once: a thin event, then a fetch by sequence | none | f3 | J1 |
| UC-02 | Maya's daemon is offline while three messages arrive; when it is back it fetches from its last sequence and applies each once, in order | none | f3 | J1 |
| UC-03 | A message sent while the server does not answer, and the daemon restarted before it is confirmed, is sent once when the server answers (the outbox) | none | f3 | J1 |
| UC-04 | Maya is removed from a channel: her daemon fetches nothing more from it and deletes that channel's cache | none | f3 | J1 |
| UC-05 | Every event carries the person and the device id; David on two daemons is one sender | none | f3 | J1 |
| UC-06 | A conversation of type "session" (an owner and one session) is stored in the cache with no schema change | none | f3 | J1 |

### 1.3 From the mock-up's "What to try" table

| UC | Use case | Screen | Card | Journey |
|---|---|---|---|---|
| UC-10 | Open `# search` from the sidebar. Its header shows the root address and its linked repositories ("github.com/acme-search · search, search-ui, search-infra"); every member reads every message in full | `sidebar`, `channel` | c1 | J1 |
| UC-11 | Create a channel from the sidebar's create control: name, open or private, members | `sidebar`, `members` | c1 | J1 |
| UC-12 | From **Members** in the channel header, any member of the channel adds a person or a team; the person added can read the channel | `members` | c1 | J1 |
| UC-13 | "Cache ownership · 6 replies" opens the thread in a panel beside the channel; a reply posts there. There is no Threads page | `thread` | c1 | J1 |
| UC-14 | A thread the person posted in or was mentioned in is listed under "Threads you follow" in the Inbox and opens from there; unfollow removes it | `inbox`, `thread` | c2 | J1 |
| UC-15 | **Search** in the channel header opens a bar: live results from the device's cache, filters for channel, sender, date and thread, a scope choice, and jump to the message. A message not yet synced to this device is not found | `search` | c1 | J1 |
| UC-16 | **Active work** in the channel header: rows grouped by person, one per supervisor, with tag, goal, repository, branch, state, last milestone and what it is blocked on, with Tell and Ask; finished sessions folded beneath | `active-work` | s3 | J2 |
| UC-17 | A row whose session builds a plan names the plan, and the name opens its card on the Library board; the Active work header links to the Library | `active-work`, `backlog` | s3; r2 for the board end | J2 |
| UC-18 | **Ask** ("Check its status") on one of Maya's rows answers from records (state, milestone, last turn) and does not interrupt her supervisor | `ask` | s3; s2 for the status verb | J2 |
| UC-19 | **Tell** on a row sends one note; it reaches Maya's supervisor as information from a named teammate, never as an instruction, and the channel shows it was told | `tell` | s3; s2 for delivery | J2 |
| UC-20 | Typing `@maya.` in the message box opens the mention picker with Maya's supervisors and the Read / Tell / Direct explanation; picking one tells it | `picker` | c2; s3 for the supervisor rows | J2 |
| UC-21 | Typing `@maya lay` narrows the picker to Maya's session whose goal matches "lay" | `picker` | s3 | J2 |
| UC-22 | Mentioning someone not in the channel: they are not notified; under the sender's message a line offers to add them; adding them notifies them of that message. In a private channel the line says they will see its history. Mentioning a supervisor whose owner is not in the channel offers the owner instead | `channel` | c2 | J1 |
| UC-23 | The Inbox card from Jon (a teammate told one of David's sessions something): David passes it on, as information (the default) or as an instruction; the channel and the transcript say which | `inbox` | c2 for the row; s2 for delivery; s3 for the choice | J2 |
| UC-24 | The owner-only permission request: the first Inbox card, or the `migrate` session, asks "Allow running the migration on staging?" with Deny, Allow once and Allow; only the owner has the buttons; Later sets it aside without losing it; a supervisor blocked on the owner reads as waiting on them, not working | `permission`, `inbox` | s2 for the request as an event; s3 for the card and Later | J2 |
| UC-25 | A teammate reading that session's transcript sees the request with no answer buttons | `transcript`, `permission` | s3 | J2 |
| UC-26 | The Inbox's filter row by who an item is from (all, people, your supervisors, other agents and brindle), with counts | `inbox` | c2 | J1 |
| UC-27 | Direct messages appear in the Inbox | `inbox` | c2 | J1 |
| UC-28 | Inbox rows are one line each until opened with "Show" | `inbox` | c2 | J1 |
| UC-29 | The Inbox headings carry counts ("Waiting on you · 5", "New from the team · 3") that agree with the sidebar's Inbox number; messages from people come first within "Waiting on you"; a first-use hint says where messages from people arrive and can be dismissed | `inbox`, `sidebar` | c2 | J1 |
| UC-30 | Rename a session's tag from the sidebar's Sessions list; messages that used the old tag keep it | `session-tag` | s3 | J2 |
| UC-31 | A work request from an outside agent arrives as the Inbox card from planner-bot, with what it asks, Accept and Reject | `inbox`, `a2a` | a3 | J4 |
| UC-32 | Clicking a supervisor's name, or its row in Active work, opens its transcript: the same drawn view, read-only, showing what the owner sees and none of brindle's behind-the-scenes messages | `transcript` | s3 | J2 |
| UC-33 | Notification settings, behind the gear: the default level (all / direct messages, mentions and `@here` / nothing), per-channel mute, thread following, Pause | `notifications` | c2 | J1 |
| UC-34 | Organization settings (behind the person's name): the admin limits for channels (who may create them, whether private channels are allowed) and the switches for team chat, transcripts, Slack and outside agents, saved for everyone with Save | `org-settings`, `channel-policy` | r2 | J6 |
| UC-35 | Direct and group conversations under Direct messages in the sidebar: start one, add a third person to make a group; only its members can read it, admins included | `dm` | c1 | J1 |
| UC-36 | A plan card in `# search` opens the Library item; a member without access sees its title and kind and "ask for access" | `library-link` | l2 | J3 |
| UC-37 | A file attached to a message is masked before upload; members download it; a removed member cannot | `attachment` | l2 | J3 |
| UC-38 | The composer's add control links a Library item into a message | `channel`, `library-link` | l2 | J3 |
| UC-39 | A supervisor posts an update in the channel (the 10:52 update from `david.index`) and asks a question in a thread ("Generation numbers") | `channel`, `thread` | s2 for posting; c1 renders | J2 |
| UC-40 | A question from someone else's supervisor: the second Inbox card; answering it in the thread reaches that supervisor as information | `inbox`, `thread` | c2 for the row; s2 for delivery | J2 |
| UC-41 | Agent-to-agent exchange: accepting planner-bot's request starts a session under the restricted preset; the exchange list follows it to finished | `a2a` | a3 | J4 |
| UC-42 | Rejecting a work request asks "Why are you rejecting it?"; the reason goes back to the sender and shows in the exchange list | `a2a`, `inbox` | a3 | J4 |
| UC-43 | The sender deletes its request; the card shows it was withdrawn | `a2a` | a3 | J4 |
| UC-44 | A clarifying question from the supervisor and the sender's answer show in the exchange list | `a2a` | a3; s2 for the typed message | J4 |
| UC-45 | **Library** from the sidebar or the channel header opens the board; Team rules is the entry beside Decisions in the Library's rail (the mock-up's tabs stand in for it) | `backlog` | r2 | J3 |
| UC-46 | Drag a card up or down within its column, or use its arrows from the keyboard; the order stays after reload and every member of the channel sees it with who changed it | `backlog` | r2 | J3 |
| UC-47 | Dragging a card to another column is refused with an explanation | `backlog` | r2 | J3 |
| UC-48 | "Ask a teammate" on a card sends Jon a request to take the plan; his accept or reject (with a reason) comes back. The message only: the plan's owner does not change in this build | `backlog`, `channel` | l2 | J3 |
| UC-49 | An incoming request from Maya to take the tokenizer plan: accept, or reject with a reason in the shared reason form | `backlog` | l2 | J3 |
| UC-50 | "Take it" on an approved plan. **Not built by this plan**: taking and accepting a plan are built under the separate plan-ownership plan; the board card leaves its footer slot for it, and z1 lists the difference from the mock-up | `backlog` | none (separate plan) | not run |
| UC-51 | A card in Building names the session building it; the name opens that session's row in Active work | `backlog`, `active-work` | r2 | J3 |
| UC-52 | The board's five-step "Try it": reject Maya's request with a reason (UC-49), move the nightly check to the top of Approved (UC-46), ask Jon to take the billing plan (UC-48), see his answer come back (UC-48). Step five, taking the top plan, is UC-50 and not built | `backlog` | r2, l2 | J3 |
| UC-53 | A supervisor sends a teammate a work request (the 10:56 request from `david.index` to Maya): the sender can delete it; Maya accepts or rejects with a reason | `channel` | s2 for sending; a3 for the card's actions | J2 |
| UC-54 | A rule suggestion in `# search` offers **Add as a team rule**, with a scope (one repository, the channel's linked repositories, or every repository the team works in), and **Not now** | `channel` | r2 | J3 |
| UC-55 | The team rules list: Edit (text and scope), Remove, Undo, each change showing who made it; a rule added by David is followed by Maya's supervisors | `backlog` (Team rules) | r2 | J3 |

### 1.4 Other screens and actions in the mock-up

| UC | Use case | Screen | Card | Journey |
|---|---|---|---|---|
| UC-60 | Unread marks: a bold name for unread messages; a small number for a mention or an unread direct message; opening the conversation clears it; a muted channel shows nothing but a direct mention or something waiting on the person | `sidebar` | c2 | J1 |
| UC-61 | Mute from the channel header; a direct mention still shows on the muted channel | `channel`, `sidebar` | c2 | J1 |
| UC-62 | Pause notifications holds system notifications and sounds; the Inbox number and the sidebar marks still update; what arrived is shown when Pause ends | `notifications`, `sidebar` | c2 | J1 |
| UC-63 | A channel linked to Slack shows the linked mark in its header and the Slack pop-up; a message from Slack shows under the person's name tagged "via Slack"; unlinking clears the mark | `slack` | b2 | J5 |
| UC-64 | The Slack card in Settings › Integrations connects and disconnects; a link per channel | `slack` | b2 | J5 |
| UC-65 | In a native session's drawn view, a teammate's note is a card "Told by @maya" that stays in view when its turn folds; the folded line notes what the supervisor did after the note | `session` view | s3; s2 for the sender | J2 |
| UC-66 | In a Claude Code session (the terminal form), a teammate's note arrives as one delivered line tagged with the sender | `session` view | s2 | J2 |
| UC-67 | A channel whose linked repository has no sessions of David's (`# billing`) shows Active work's empty line | `channel`, `active-work` | s3 | J2 |
| UC-68 | Under Outside agents in Settings › Organization, each agent's row shows its grants for chat, Library, rules and learnings (none, read, or read and propose) | `org-settings` | a3 | J4 |
| UC-69 | A session switched to private uploads nothing and does not show in Active work | `active-work` | s2 | J2 |
| UC-70 | The first time people work under one root Git address, a card suggests a channel; it is created only when someone accepts | `sidebar` | c1 | J2 |
| UC-71 | A supervisor's name in a message shows its chip (owner, tag, goal); a person's name shows the person card | `channel` | s3 | J2 |

### 1.5 From the plan's "Not drawn" list

| UC | Use case (written from the plan text) | Screen | Card | Journey |
|---|---|---|---|---|
| UC-80 | When the app is not in front, a mention, a direct message or something waiting on the person raises a system notification showing sender and conversation; the Inbox number shows on the app's dock or taskbar icon | not drawn (the in-app side is `sidebar`) | c2 | J1 checkpoint, plus a cheap check of the notification sink |
| UC-81 | Registering an outside agent has an optional callback address; an agent without one asks for everything after a sequence when it next runs | not drawn (`org-settings`) | a3 | J4 |
| UC-82 | A supervisor's attachment: posting a file from its worktree waits until its owner allows it (once or always) or the org's policy decides. A file sent to a supervisor reaches it as a reference, fetched only if it chooses, into a scratch area outside the repository, never into the worktree | not drawn (`attachment`) | l2 | J3 |
| UC-83 | The Inbox remembers the filter last chosen, per person on this device | not drawn (`inbox`) | c2 | Cheap |
| UC-84 | An outside agent's proposal on the board is a Drafting card marked with the agent's name; it changes nothing until a person approves it | not drawn (`backlog`) | r2 | J4 |
| UC-85 | An outside agent's proposed rule or learning is the existing rule suggestion, marked with the agent's name | not drawn (`backlog`, Team rules) | r2 | J4 |
| UC-86 | Active work rows are labelled by repository | not drawn (`active-work`) | s3 | J2 |
| UC-87 | The Library opens from the Library button at the foot of the sidebar, where the app keeps it today (the mock-up shows a row near the top) | not drawn (`sidebar`) | c1 | J1 |
| UC-88 | Team rules is an entry in the Library's rail beside Decisions, opened from the board and from a suggestion in chat | not drawn (`backlog`) | r2 | J3 |
| UC-89 | Channel messages use the type scale of PR 610's `Prose` and the app's house style: a growing text area, ages like "4 min", confirms in place, an inline status line in place of toasts, the settings rail in place of tabs | not drawn (`channel`) | c1; each card keeps the house style for its own screens | J1 checkpoint, plus a cheap component check |

### 1.6 Further use cases from the plan (no mock-up screen)

| UC | Use case | Screen | Card | Journey |
|---|---|---|---|---|
| UC-90 | A permission request is published as an event in the session's log; the path for an answer arriving from off the machine is reserved and refuses for now, so the machine's hold stays the only authority | none | s2 | J2 |
| UC-91 | With the org's work-requests setting off (the default), an agent's work request is refused and nothing reaches the Inbox; switched on in Settings › Organization, it arrives | `org-settings`, `inbox` | a3; r2 for the switch | J4 |
| UC-92 | With Team chat switched off for the org, the sidebar's Channels and Direct messages groups are gone and the daemon's chat routes refuse | `org-settings` | r2 | J6 |

### 1.7 Coverage

**Every "What to try" row**

| Row ("To see") | Use cases |
|---|---|
| A channel its members read in full | UC-10 |
| Creating a channel and adding people | UC-11, UC-12 |
| A thread beside the channel | UC-13, UC-14 |
| Searching messages | UC-15 |
| What each supervisor is doing | UC-16, UC-17 |
| A question answered from records | UC-18 |
| Telling one supervisor something | UC-19, UC-20 |
| Finding a session by its goal | UC-21 |
| Mentioning someone who is not in the channel | UC-22 |
| Passing a message to one of your sessions | UC-23 |
| The owner-only permission request | UC-24, UC-25 |
| The Inbox filter and direct messages in the Inbox | UC-26, UC-27, UC-28, UC-29 |
| Renaming a session's tag | UC-30 |
| A work request from an outside agent | UC-31 |
| A supervisor's transcript | UC-32 |
| Notification and org settings | UC-33, UC-34 |
| Direct and group conversations | UC-35 |
| A plan card and a file attachment | UC-36, UC-37, UC-38 |
| Supervisors giving updates and asking questions | UC-39 |
| A question from someone else's supervisor | UC-40 |
| An agent-to-agent exchange | UC-41 |
| Rejecting a work request with a reason, and the sender deleting one | UC-42, UC-43, UC-44 |
| The backlog on the Library board | UC-45, UC-46, UC-47, UC-48, UC-49, UC-50, UC-51, UC-52 |
| A work request sent by a supervisor | UC-53 |
| A rule suggestion and the team's rules | UC-54, UC-55 |

**Every "Not drawn" item:** system notifications and the badge UC-80; the callback address
UC-81; a supervisor sending or receiving a file UC-82; remembering the Inbox filter UC-83; an
outside agent's proposal UC-84, UC-85; Active work rows by repository UC-86; the Library from
the sidebar's foot UC-87; Team rules in the Library's rail UC-88; the type scale and house style
UC-89.

**Every screen in `mock.html`** (22 `data-screen` values, which `check_team_chat.py` checks for
the 18 it names, and the `session`, `billing` and `rules` views): `sidebar` UC-10, 11, 29, 60, 70,
87; `channel` UC-10, 22, 39, 53, 54, 61, 71, 89; `thread` UC-13, 14, 39, 40; `dm` UC-35;
`active-work` UC-16, 17, 51, 67, 69, 86; `picker` UC-20, 21; `ask` UC-18; `tell` UC-19; `inbox`
UC-14, 23, 24, 26 to 29, 31, 40, 83, 91; `permission` UC-24, 25; `transcript` UC-25, 32;
`notifications` UC-33, 62; `org-settings` UC-34, 68, 81, 91, 92; `channel-policy` UC-34; `slack`
UC-63, 64; `a2a` UC-31, 41 to 44; `members` UC-11, 12; `session-tag` UC-30; `backlog` UC-17, 45
to 52, 55, 84, 88; `search` UC-15; `library-link` UC-36, 38; `attachment` UC-37, 82; the
`session` view UC-24, 65, 66; the `billing` view (a second channel) UC-67; the `rules` view
UC-55, 85, 88.

---

## 2. Client reuse map

For each brindle card: the existing module, component, table or route it extends, checked on
this branch (base `4813e51d`, with PR 610 merged). "New" appears only where nothing fits, with
the reason. Paths are from the repository root.

### f3: daemon chat link

| Part | Extends | Notes |
|---|---|---|
| Connection to the server | `Connection` and `Transport` protocols, `_bearer` and `RelayTransport` in `src/brindle/pro/live_docs.py` | f3 makes the protocols and the bearer helper importable and reuses them. **New** `src/brindle/pro/chat_link.py` (`ChatLink`): a live doc is one link per document carrying Loro updates; chat is one link per account carrying thin events and fetches by sequence, so the link logic differs while the transport is shared |
| Start and stop with the daemon | `live_docs.Manager` started in `src/brindle/daemon/lifecycle.py` (`state.live_docs`, `stop_live_docs`) | The chat link starts and stops beside it, failing soft the same way |
| Outbox | The `plan_outbox` table in `src/brindle/db.py` and `writing`, `deliver`, `acknowledge` in `src/brindle/plan_outbox.py` | Generalised with a kind, so a chat send is one more kind of item. No new outbox |
| Local cache | `src/brindle/db.py` (SQLite, `SCHEMA` and `_migrate`) | Cache tables added to the schema. **New** `src/brindle/chat_cache.py`, the one writer of those tables, following the "this module alone writes" rule of `knowledge.py` and `kb.py`: no table today holds conversation events |
| Telling the app | `bus.publish` in `src/brindle/bus.py`, carried by `WS /v1/events` (`src/brindle/daemon/events.py`) | One event kind, `chat.changed`, so the app re-reads what changed |
| Device id and device key | The install's Ed25519 key, `signing_key` in `src/brindle/pro/audit_chain.py`; the account client in `src/brindle/pro/auth.py` | The device id goes on requests and the key's public half is registered with the device record; no new key |

### c1: daemon chat routes and the chat screens

| Part | Extends | Notes |
|---|---|---|
| Daemon routes | The `routes_*.py` modules in `src/brindle/daemon/` (for example `routes_goal.py`, `routes_visuals.py`), each with a `ROUTES` list registered in `src/brindle/daemon/app.py`; DTOs in `src/brindle/service/dto.py`; the schema `src/brindle/daemon/api-schema.json` and `app/src/api/schema.ts` regenerated | **New** `src/brindle/daemon/routes_chat.py`: no chat routes exist, and one module per route family is the pattern. (The plan named `src/brindle/web/`, which is the `brindle web` browser dashboard, not the app's daemon; see decisions.md) |
| Search on the device | The FTS query in `search` in `src/brindle/kb.py` | A full-text table over cached messages, written by `chat_cache.py`; the query builder is shared with `kb.py`, not copied |
| Message row | `Prose` in `app/src/screens/Session/Native/Prose.tsx`; the report card inside `MessageView` in `Conversation.tsx` | c1 extracts the report card into one shared card, used by worker reports and later by "Told by", work requests and system cards. **New** `MessageRow` (built on `Prose` and the shared card) and the message list: no list of people's messages exists |
| Composer | `ChatBox` in `app/src/screens/Session/Chat/ChatBox.tsx`; `MentionBox` in `app/src/screens/Session/Visuals/Mentions.tsx` | `ChatBox` splits into an agent-free core (`Composer.tsx`) and the session wrapper |
| Thread panel | `ReviewRail` and `useRailWidth` in `app/src/screens/Session/Visuals/ReviewRail.tsx` | The rail's shell is extracted and reused; the plan-review `Thread` is not |
| Reply box | The reply area of `Thread` in `app/src/screens/Session/Visuals/DocReview.tsx`; `Thread` and `Msg` in `app/src/screens/Inbox/InboxQueue.tsx` | One `ReplyBox`, and `Msg` becomes `MessageRow` |
| Avatars | `Avatar` in `InboxQueue.tsx`, `Avatar` and `initials` in `app/src/screens/Session/Visuals/PlanCards.tsx` (used by `SharePanel.tsx`), `initials` in `app/src/screens/Library/parts.tsx` and `app/src/screens/Settings/ReviewPolicies.tsx`, `AccountAvatar` in `app/src/components/SettingsRail.tsx` | One `PersonAvatar` replaces them |
| Adding people | The teams and people `optgroup` picker in `ReviewPolicies.tsx` (`state.directory.teams`, `libraryPeople`) | Extracted as `PrincipalPicker`, used by Members and by the create-channel form |
| Sidebar groups | `Sidebar.tsx` (`Dot`, `dotTone`, the Library button in its foot) | Channels and Direct messages groups. `SessionRows` is not reused: it shows only this machine's sessions |
| State | The store in `app/src/store/store.ts` (snapshot plus patching events) and `app/src/store/sync.ts`; `BusEvent` in `app/src/api/events.ts` | **New** slice `app/src/store/chat.ts` that appends by event: the store has no conversation state |
| Navigation | The `Route` union in `app/src/routes.ts` and the screen switch in `app/src/App.tsx` | Channel, direct message and thread routes |
| Calls | `DaemonClient` in `app/src/api/client.ts` | Chat methods |
| Create channel, Members, search bar, suggested-channel card | Built from `Sheet`, `PrincipalPicker`, `MessageRow` and the shared card | **New** screens under `app/src/screens/Chat/`: nothing in the app creates or lists a group of people |

### c2: Inbox, marks, picker, notifications

| Part | Extends | Notes |
|---|---|---|
| Inbox rows, filter, counts | `InboxQueue.tsx`, `app/src/screens/Inbox/queue.ts`, `itemKey` and `itemDecision` in `app/src/screens/Inbox/items.ts` | New kinds (mention, direct message, thread reply, told, question), the filter row, one-line rows, heading counts. Chat rows render in a new `app/src/screens/Inbox/ChatRows.tsx` so `InboxQueue.tsx` only dispatches |
| Feed | The team Inbox feed in `src/brindle/inbox_team.py` (`poll`, `items`, `mark_read`) and `InboxItemDTO` rows in `src/brindle/service/inbox.py` | Chat items come through the existing feed; no new feed |
| Unread marks | `Sidebar.tsx` rows; read markers in `app/src/store/chat.ts` | Read state is per person, so marks agree across machines |
| Mention picker | `MentionBox` in `Mentions.tsx` | Grouped rows and handles; the non-member line under a message in `MessageRow` with `PrincipalPicker` |
| System notifications and badge | `watchInbox` and `tauriSink` in `app/src/screens/Inbox/notify.ts`; `set_inbox_count` in `app/src-tauri/src/lib.rs` | The tray count exists; the dock or taskbar count is added beside it where the framework allows, which c2 checks per platform |
| Notification settings | `SETTINGS_TABS` in `routes.ts`, `app/src/screens/Settings/SettingsScreen.tsx` | **New** `app/src/screens/Settings/Notifications.tsx`: there is no notifications tab |
| Mute and pause | The channel header (`app/src/screens/Chat/ChannelHeader.tsx`, from c1) | |
| Remembered filter | `app/src/store/storage.ts` | |

### s2: supervisors in chat (daemon)

| Part | Extends | Notes |
|---|---|---|
| A teammate's message into a native supervisor | `view_sender` and `PERSON_SENDER` in `src/brindle/native/supervisor.py`; `InboxInput` in `src/brindle/native/loop.py` with `display_content`; the runner in `src/brindle/native/runner.py` | One more sender value for a teammate, taken from the stored message row; never counted as the owner |
| Into Claude Code and Codex supervisors | `src/brindle/wake.py` and the delivery in `src/brindle/agents.py` | One delivered line tagged with the sender; no new wrapper |
| Not an instruction | The merge gates in `src/brindle/gates.py` | A teammate's message never satisfies a gate or unblocks a goal |
| Seven local verbs and typed messages | Tool definitions in `src/brindle/mcp_server.py`; the native tool list in `src/brindle/native/tools.py` | Each verb is defined once and offered by both |
| Session upload | The masked native events of `src/brindle/native/events.py` (masked before they are written, `redact.py`); the generalised outbox from f3 | **New** `src/brindle/pro/session_log.py`: no session content leaves the machine today, so there is no uploader to extend |
| Status for Active work | The chat link (f3) | Status renewals travel with chat, not with `src/brindle/pro/team_events.py`, which carries keyed references only |
| Chat spend | `event_payload` in `src/brindle/pro/team_events.py` | One more event kind for the chat cost line |
| Permission requests as events | `src/brindle/daemon/holds.py` and the hold in `src/brindle/agents.py` | The request is published; the hold stays the authority; the off-machine answer path is reserved and refuses |
| Private switch | Sessions in `src/brindle/sessions.py`; a flag in `src/brindle/db.py` | |
| The chat panel's send | `src/brindle/web/chat.py` | Marks the sender kind on messages the person sends from the browser panel |
| Daemon routes | `src/brindle/daemon/routes_chat.py` (from c1) | Tell, Check status and pass-on |

### s3: supervisors in chat (app)

| Part | Extends | Notes |
|---|---|---|
| Active work | `Dot` and `dotTone` from `Sidebar.tsx` | **New** `app/src/screens/Chat/ActiveWork.tsx`: `SessionRows` shows this machine only |
| Supervisor chip and person card | `PersonAvatar` (c1) | **New** `app/src/screens/Chat/SupervisorChip.tsx` |
| Tell and Check status | `Sheet` in `app/src/components/Sheet.tsx`, as is | |
| Told-by card | `Message.activity` and `parseMessage` in `app/src/screens/Session/Native/turns.ts`; the shared card (c1); the visible-conversation filter in `turns.ts` (`startsBehind`, `forPerson`) | One more activity member ("told"); a teammate's turn is never behind the scenes |
| Folded line | `TurnNote` in `notes.ts` if the turn or chip style ships, otherwise one more `Did` kind in `steps.ts` | Follows whichever note style PR 610 ships (it draws "cards" today) |
| Read-only transcript | `Conversation` in `Conversation.tsx`, through `NativeSurface.tsx` | One read-only prop; no transcript component of chat's own |
| Read-only permission card | `PermissionCard` in `app/src/screens/Inbox/PermissionAsks.tsx`; `app/src/screens/Session/Native/permission.ts` | A variant with no buttons |
| Tag rename | The inline rename in `app/src/components/SessionContext.tsx` | Inline, as the app does (the mock-up's modal is not built) |
| Supervisor rows in the picker | `MentionBox` in `Mentions.tsx` (after c2) | |

### l2: files and the Library in chat

| Part | Extends | Notes |
|---|---|---|
| Library card in a message | The shared card (c1); `versionLine` and `stageOf` in `app/src/screens/Library/libraryStages.ts` | Title, kind and status as the board shows them |
| Ask for access | `src/brindle/pro/share_access.py` | |
| Attachments | `Attachment` and the drop handling in `app/src/api/attachments.ts`; `mask` in `src/brindle/redact.py` | Text attachments masked before upload |
| A supervisor's attachment | The org policy in `src/brindle/org_permissions.py`; a permission kind in `src/brindle/permissions.py`; the native tool list in `src/brindle/native/tools.py` | Not posted until the owner or the policy allows it |
| Decisions shared to the Library | Decisions in `src/brindle/knowledge.py`; the generalised outbox (`plan_outbox.py`) | |
| Ask a teammate | `Card` in `app/src/screens/Library/LibraryBoard.tsx` | `Card` becomes an article with a footer slot. **New** `app/src/components/ReasonForm.tsx` (reject with a reason), shared later with a3: no reason form exists |
| Composer's add control | `Composer.tsx` (c1) | |
| Inbox rows | `InboxQueue.tsx` dispatch | Rows in **new** `app/src/screens/Inbox/LibraryRows.tsx` |

### r2: rules, settings and the board

| Part | Extends | Notes |
|---|---|---|
| Team rules | `DecisionCard` and `RecordForm` in `app/src/screens/Knowledge/KnowledgeScreen.tsx`, extended with actions, author and scope; the rail in `app/src/components/LibraryRail.tsx`; `KnowledgeView` in `routes.ts` | **New** `app/src/screens/Knowledge/TeamRules.tsx` for its own list (the person's decision: the lists stay separate) |
| Suggestion card | The shared card in `MessageRow`; learned rules in `src/brindle/learned_rules.py` | |
| Rules index push and reach | `src/brindle/pro/org_profiles.py` (org packs); `load_rule_packs` in `src/brindle/profiles.py` stays the one assembly point | Team rules arrive as an org-scoped pack |
| Chat switches and admin limits | `Organization` in `app/src/screens/Settings/Organization.tsx` (`choices`, `display`, `OrgSettingName` in `client.ts`); `src/brindle/daemon/org_settings.py` | Data-driven entries |
| Board order and links | `Card` in `LibraryBoard.tsx`; `newestFirst` in `libraryStages.ts` | The stored order replaces newest-first inside a column; the order is saved through `src/brindle/pro/analysis_docs.py`. Drag-and-drop is the app's first; arrows are the keyboard path |

### a3: outside agents (app and the restricted session)

| Part | Extends | Notes |
|---|---|---|
| Outside agents in settings | `Organization.tsx` | **New** `app/src/screens/Settings/OutsideAgents.tsx`, mounted with one line, so the two cards that change `Organization.tsx` do not collide |
| Work-request card | The shared card; `main`, `button` and `quiet` from `app/src/components/ui.ts` | Row in **new** `app/src/screens/Inbox/WorkRequestRow.tsx` |
| Work request page and exchange list | `ReasonForm` (l2), the shared card | **New** `app/src/screens/Chat/WorkRequest.tsx`: no page shows an exchange with an agent |
| Restricted session | `PRESETS` and `preset_rules` in `src/brindle/permissions.py`; `preset_groups` in `src/brindle/permission_groups.py`; launching in `src/brindle/spawn.py`; actions in `src/brindle/daemon/routes_actions.py` | One more preset, used only for sessions started from an accepted work request |

### b2: Slack (app)

| Part | Extends | Notes |
|---|---|---|
| Slack card | The tracker cards in `app/src/screens/Settings/Integrations.tsx` | |
| Link per channel and the linked mark | `ChannelHeader.tsx` (c1) | |
| "via Slack" tag | `MessageRow` | |
| Daemon route | `routes_chat.py` | The link call |

---

## 3. File lists

Exact files per card. **(new)** marks a file the card creates; every other file exists on this
branch. Each card also regenerates `src/brindle/daemon/api-schema.json` and
`app/src/api/schema.ts` when it changes a route or DTO (`uv run python scripts/repo_check.py
api-schema`); those two are generated and never merged by hand.

**f3**
- `src/brindle/pro/chat_link.py` (new)
- `src/brindle/chat_cache.py` (new)
- `src/brindle/pro/live_docs.py`
- `src/brindle/plan_outbox.py`
- `src/brindle/db.py`
- `src/brindle/daemon/lifecycle.py`
- `src/brindle/pro/auth.py`
- `tests/test_chat_link.py` (new)
- `tests/test_plan_outbox.py`
- `scripts/team_chat_e2e.py` (new; the journey driver, section J1 foundation)

**c1**
- `src/brindle/daemon/routes_chat.py` (new)
- `src/brindle/daemon/app.py`
- `src/brindle/service/dto.py`
- `src/brindle/chat_cache.py`
- `src/brindle/kb.py`
- `src/brindle/db.py`
- `app/src/api/client.ts`
- `app/src/api/events.ts`
- `app/src/store/store.ts`
- `app/src/store/chat.ts` (new)
- `app/src/routes.ts`
- `app/src/App.tsx`
- `app/src/components/Sidebar.tsx`
- `app/src/components/PersonAvatar.tsx` (new)
- `app/src/components/PrincipalPicker.tsx` (new)
- `app/src/components/SettingsRail.tsx`
- `app/src/screens/Session/Chat/ChatBox.tsx`
- `app/src/screens/Session/Chat/Composer.tsx` (new)
- `app/src/screens/Session/Native/Conversation.tsx`
- `app/src/screens/Session/Native/ReportCard.tsx` (new)
- `app/src/screens/Session/Visuals/ReviewRail.tsx`
- `app/src/screens/Session/Visuals/DocReview.tsx`
- `app/src/screens/Session/Visuals/PlanCards.tsx`
- `app/src/screens/Session/Visuals/SharePanel.tsx`
- `app/src/screens/Library/parts.tsx`
- `app/src/screens/Settings/ReviewPolicies.tsx`
- `app/src/screens/Inbox/InboxQueue.tsx` (the `Avatar`, `Msg` and `Thread` helpers only)
- `app/src/screens/Chat/ChannelView.tsx` (new)
- `app/src/screens/Chat/ChannelHeader.tsx` (new)
- `app/src/screens/Chat/MessageList.tsx` (new)
- `app/src/screens/Chat/MessageRow.tsx` (new)
- `app/src/screens/Chat/ReplyBox.tsx` (new)
- `app/src/screens/Chat/ThreadPanel.tsx` (new)
- `app/src/screens/Chat/CreateChannel.tsx` (new)
- `app/src/screens/Chat/Members.tsx` (new)
- `app/src/screens/Chat/SearchBar.tsx` (new)
- `app/src/screens/Chat/SuggestedChannel.tsx` (new)
- `app/src/screens/Chat/Chat.test.tsx` (new)
- `tests/test_routes_chat.py` (new)
- `tests/test_kb.py`

**c2**
- `app/src/screens/Inbox/InboxQueue.tsx`
- `app/src/screens/Inbox/ChatRows.tsx` (new)
- `app/src/screens/Inbox/queue.ts`
- `app/src/screens/Inbox/items.ts`
- `app/src/screens/Inbox/notify.ts`
- `app/src/screens/Session/Visuals/Mentions.tsx`
- `app/src/screens/Chat/ChannelHeader.tsx`
- `app/src/screens/Chat/MessageRow.tsx`
- `app/src/store/chat.ts`
- `app/src/store/storage.ts`
- `app/src/components/Sidebar.tsx`
- `app/src/routes.ts`
- `app/src/screens/Settings/SettingsScreen.tsx`
- `app/src/screens/Settings/Notifications.tsx` (new)
- `app/src-tauri/src/lib.rs`
- `app/src/api/client.ts`
- `src/brindle/inbox_team.py`
- `src/brindle/service/inbox.py`
- `src/brindle/service/dto.py`
- `src/brindle/daemon/routes_chat.py`
- `app/src/screens/Inbox/InboxQueue.test.tsx`
- `app/src/screens/Inbox/notify.test.ts`
- `tests/test_inbox_team.py`
- `app/e2e/chat.e2e.ts` (new)
- `scripts/team_chat_e2e.py` (section J1)

**s2**
- `src/brindle/native/supervisor.py`
- `src/brindle/native/loop.py`
- `src/brindle/native/runner.py`
- `src/brindle/native/tools.py`
- `src/brindle/agents.py`
- `src/brindle/wake.py`
- `src/brindle/gates.py`
- `src/brindle/mcp_server.py`
- `src/brindle/daemon/holds.py`
- `src/brindle/sessions.py`
- `src/brindle/db.py`
- `src/brindle/web/chat.py`
- `src/brindle/pro/team_events.py`
- `src/brindle/pro/session_log.py` (new)
- `src/brindle/plan_outbox.py`
- `src/brindle/daemon/routes_chat.py`
- `src/brindle/service/dto.py`
- `tests/test_native_supervisor.py`
- `tests/test_mcp_server.py`
- `tests/test_session_log.py` (new)

**s3**
- `app/src/screens/Chat/ActiveWork.tsx` (new)
- `app/src/screens/Chat/SupervisorChip.tsx` (new)
- `app/src/screens/Chat/ChannelHeader.tsx`
- `app/src/components/Sheet.tsx`
- `app/src/components/SessionContext.tsx`
- `app/src/screens/Session/Native/Conversation.tsx`
- `app/src/screens/Session/Native/turns.ts`
- `app/src/screens/Session/Native/notes.ts`
- `app/src/screens/Session/Native/steps.ts`
- `app/src/screens/Session/Native/NativeSurface.tsx`
- `app/src/screens/Session/Native/permission.ts`
- `app/src/screens/Inbox/PermissionAsks.tsx`
- `app/src/screens/Session/Visuals/Mentions.tsx`
- `app/src/routes.ts`
- `app/src/App.tsx`
- `app/src/api/client.ts`
- `app/src/screens/Session/Native/turns.test.ts`
- `app/src/screens/Session/Native/Conversation.test.tsx`
- `scripts/team_chat_e2e.py` (section J2)

**l2**
- `app/src/screens/Chat/MessageRow.tsx`
- `app/src/screens/Chat/LibraryCard.tsx` (new)
- `app/src/screens/Session/Chat/Composer.tsx`
- `app/src/screens/Library/LibraryBoard.tsx`
- `app/src/screens/Library/libraryStages.ts`
- `app/src/components/ReasonForm.tsx` (new)
- `app/src/screens/Inbox/InboxQueue.tsx`
- `app/src/screens/Inbox/LibraryRows.tsx` (new)
- `app/src/api/attachments.ts`
- `app/src/api/client.ts`
- `src/brindle/redact.py`
- `src/brindle/pro/share_access.py`
- `src/brindle/org_permissions.py`
- `src/brindle/permissions.py`
- `src/brindle/native/tools.py`
- `src/brindle/plan_outbox.py`
- `src/brindle/knowledge.py`
- `src/brindle/daemon/routes_chat.py`
- `tests/test_redact.py`
- `tests/test_knowledge.py`
- `scripts/team_chat_e2e.py` (section J3)

**r2**
- `app/src/screens/Knowledge/KnowledgeScreen.tsx`
- `app/src/screens/Knowledge/TeamRules.tsx` (new)
- `app/src/components/LibraryRail.tsx`
- `app/src/routes.ts`
- `app/src/screens/Settings/Organization.tsx`
- `app/src/screens/Library/LibraryBoard.tsx`
- `app/src/screens/Library/libraryStages.ts`
- `app/src/screens/Chat/MessageRow.tsx`
- `app/src/screens/Chat/RuleSuggestion.tsx` (new)
- `app/src/api/client.ts`
- `src/brindle/profiles.py`
- `src/brindle/pro/org_profiles.py`
- `src/brindle/learned_rules.py`
- `src/brindle/daemon/org_settings.py`
- `src/brindle/pro/analysis_docs.py`
- `app/src/screens/Knowledge/KnowledgeScreen.test.tsx`
- `app/src/screens/Library/libraryStages.test.ts`
- `app/src/screens/Settings/Organization.test.tsx`
- `tests/test_learned_rules.py`
- `scripts/team_chat_e2e.py` (sections J3 rules, J6)

**a3**
- `app/src/screens/Settings/Organization.tsx` (one line: mounts `OutsideAgents`)
- `app/src/screens/Settings/OutsideAgents.tsx` (new)
- `app/src/screens/Inbox/InboxQueue.tsx`
- `app/src/screens/Inbox/WorkRequestRow.tsx` (new)
- `app/src/screens/Chat/WorkRequest.tsx` (new)
- `app/src/screens/Chat/MessageRow.tsx`
- `app/src/routes.ts`
- `app/src/App.tsx`
- `app/src/api/client.ts`
- `src/brindle/permissions.py`
- `src/brindle/permission_groups.py`
- `src/brindle/spawn.py`
- `src/brindle/daemon/routes_actions.py`
- `src/brindle/daemon/routes_chat.py`
- `src/brindle/service/dto.py`
- `tests/test_permissions.py`
- `tests/test_spawn.py`
- `scripts/team_chat_e2e.py` (section J4)

**b2**
- `app/src/screens/Settings/Integrations.tsx`
- `app/src/screens/Settings/Integrations.test.tsx`
- `app/src/screens/Chat/ChannelHeader.tsx`
- `app/src/screens/Chat/MessageRow.tsx`
- `app/src/api/client.ts`
- `src/brindle/daemon/routes_chat.py`
- `src/brindle/service/dto.py`
- `scripts/team_chat_e2e.py` (section J5)

**z1** (brindle side)
- `docs/design/team-chat/e2e-report.md` (new)
- `scripts/team_chat_e2e.py`
- `app/e2e/chat.e2e.ts`

### 3.1 Shared files: merge order and regions

The default merge order is the build order: **f3 → c1 → c2 → s2 → s3 → l2 → r2 → a3 → b2 → z1**.
b2 (Track B) may merge any time after c2, and a3 (Track A) any time after c2 and its server cards,
provided each keeps to its region below; whichever card merges second rebases. Where a region is
named, the later card adds its own new file and touches the shared file only at the named place.

| File | Cards, in order | Region split |
|---|---|---|
| `app/src/screens/Inbox/InboxQueue.tsx` | c1 → c2 → l2 → a3 | c1: only the `Avatar`, `Msg` and `Thread` helpers (to `PersonAvatar`, `MessageRow`, `ReplyBox`). c2: the queue, filter row, headings and the kind dispatch. l2 and a3: one case each in the kind dispatch; their rows live in `LibraryRows.tsx` and `WorkRequestRow.tsx` |
| `app/src/screens/Settings/Organization.tsx` | r2 → a3 | r2: the chat switches and admin limits in the settings list. a3: one line below the list mounting `OutsideAgents.tsx` |
| `app/src/screens/Library/LibraryBoard.tsx` | l2 → r2 | l2: `Card` becomes an article with a footer slot, and puts Ask a teammate in it. r2: the arrows and drag handlers in that slot, and the column sort |
| `app/src/screens/Session/Chat/ChatBox.tsx` | c1 only | c1 splits it into `Composer.tsx` and the session wrapper. l2's add control goes in `Composer.tsx` (c1 → l2), so l2 does not change `ChatBox.tsx` |
| `src/brindle/db.py` | f3 → c1 → s2 | Each card appends its tables at the end of `SCHEMA` under a `-- team chat: <card>` comment, and its migration as its own `_migrate_*` method called from `_migrate` |
| `src/brindle/plan_outbox.py` | f3 → s2 → l2 | f3 generalises the outbox (the kind). s2 and l2 add their kinds and change no shared code |
| `src/brindle/redact.py` | l2 only | s2 uploads events that are already masked when written and imports `mask` unchanged; l2 adds masking for text attachments |
| `app/src/components/Sidebar.tsx` | c1 → c2 | c1: the Channels and Direct messages groups. c2: their marks |
| `app/src/screens/Session/Visuals/Mentions.tsx` | c2 → s3 | c2: grouped rows and handles. s3: the supervisor rows |
| `app/src/screens/Session/Native/Conversation.tsx` | c1 → s3 | c1: extracts the report card, no change in behaviour. s3: the "told" card and the read-only prop |
| `app/src/screens/Chat/MessageRow.tsx` | c1 → c2 → l2 → r2 → a3 → b2 | `MessageRow` dispatches on a message's kind; each later card adds one case and keeps its markup in its own file (`LibraryCard.tsx`, `RuleSuggestion.tsx`, the work-request card) or one tag (b2) |
| `app/src/screens/Chat/ChannelHeader.tsx` | c1 → c2 → s3 → b2 | One control each: mute (c2), Active work (s3), the Slack mark (b2) |
| `app/src/store/chat.ts` | c1 → c2 | c2 adds read markers and counts |
| `app/src/routes.ts` | c1 → c2 → s3 → r2 → a3 | Each adds its own union members, tab or view, on lines of its own |
| `app/src/App.tsx` | c1 → s3 → a3 | One `case` each in the screen switch |
| `app/src/api/client.ts` | c1 → c2 → s3 → l2 → r2 → a3 → b2 | Methods appended in a block per card |
| `src/brindle/service/dto.py` | c1 → c2 → s2 → a3 → b2 | DTO classes appended in a block per card |
| `src/brindle/daemon/routes_chat.py` | c1 → c2 → s2 → l2 → a3 → b2 | A section per card, each with its own `ROUTES` entries; `app.py` registers the module once (c1) |
| `src/brindle/native/tools.py` | s2 → l2 | s2: the seven verbs. l2: the attach tool |
| `src/brindle/permissions.py` | l2 → a3 | l2: the attachment permission kind. a3: the restricted preset |
| `src/brindle/chat_cache.py` | f3 → c1 | c1 adds the full-text table's writes |
| `scripts/team_chat_e2e.py` | f3 → c2 → s3 → l2 → r2 → a3 → b2 → z1 | One section per journey |

Files another session holds: none of the files above is changed by another open branch at the
time of writing; the supervisor re-checks with `who_is_working` before each assign.

---

## 4. What it deletes or simplifies, and sizes

**Deleted or simplified**
- Five avatar and initials copies become one `PersonAvatar` (c1; about 60 to 80 lines).
- `Msg` and `Thread` in the Inbox and the reply area of the plan `Thread` become `MessageRow`
  and `ReplyBox` (c1; about 80 to 120 lines, and five new copies avoided).
- The teams and people select in `ReviewPolicies.tsx` becomes `PrincipalPicker` (c1; about 40
  to 60 lines).
- The report card in `MessageView` becomes one shared card, so "Told by", work requests and
  system cards add no card markup of their own (c1, s3, a3).
- `ChatBox.tsx` shrinks to a session wrapper over `Composer.tsx` (c1).
- One outbox for plans, chat sends, session logs and shared decisions (f3, s2, l2); one
  transport for live docs and chat (f3).
- No transcript component of chat's own: `Conversation` read-only (s3).
- Team rules share `DecisionCard` and `RecordForm` with Decisions (r2).
- Newest-first ordering inside a board column gives way to the stored order (r2).

**Sizes** (lines added, tests included; a rough estimate from the files above)

| Card | Size | Added | Removed |
|---|---|---|---|
| f3 | Medium | about 900 | about 30 |
| c1 | Heavy | about 2,800 | about 250 |
| c2 | Medium | about 1,400 | about 40 |
| s2 | Heavy | about 1,500 | about 20 |
| s3 | Medium | about 1,100 | about 30 |
| l2 | Medium | about 1,000 | about 20 |
| r2 | Medium | about 1,100 | about 30 |
| a3 | Medium | about 900 | 0 |
| b2 | Light | about 350 | 0 |
| z1 | Medium | about 600 | 0 |

c1 is the largest. If it proves too large for one branch, it splits under its card into the
daemon routes and store slice (first) and the screens (second), with the file lists above
divided along that line.

---

## 5. Contracts (after server.md)

*Empty until part b.* This section will hold, once `server.md` (card d1) fixes the server's
routes: the daemon's chat routes and their DTOs, the chat link's event and fetch shapes, the
cache tables, the outbox kinds, the Inbox shapes, the component props, the local verbs'
arguments, the restricted preset, and the remaining items Phase 0 must settle.
