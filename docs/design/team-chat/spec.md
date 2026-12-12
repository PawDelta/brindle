# Team chat: specification (brindle half)

The code-level design of team chat in brindle: the daemon and the desktop app. The design itself
is in the team-chat plan, which is kept private and is not copied here. The server half, with
every route, payload and table, is `server.md` in the server repository, pawdelta-web, in its
own team-chat design folder (card d1). It is not a file of this repository.
The interface reference is the clickable mock-up beside this file, `mock.html`, which
`check_team_chat.py` checks. Decisions taken while writing this are in `decisions.md`, and the
dependency check is in `preflight.md`.

**Status.** Parts a and b of card d2. Part a: use cases, the client reuse map, file lists,
shared-file order, deletions and sizes (sections 1 to 4). Part b: the contracts (section 5), a
heading for each item the plan's "Phase 0 must also settle" list gives brindle (section 6), each
card's confirmed file list and its one failing test (section 7), and the stub convention part c
builds to (section 8). Server and security detail is referenced by the names `server.md` gives
it and is not copied here.

**Contract changes requested of server.md.** Five, none of which blocks a brindle card from
starting; the sign-off list at the end of server.md ("For the contract sign-off with d2") is
answered point by point in section 6, item 1. R5 was added after the Phase 0 review, round 1
(`phase0-review.md`, blocking 2).

| # | Where in server.md | Requested | Why | Until it lands |
|---|---|---|---|---|
| R1 | "Routes: settings, rules, findings, order (r1)" and "Settle 7" | A read route for a repository's pooled finding keys: `GET /orgs/{org_id}/chat/findings?repo=<address>`, answering `{"findings": [{"key", "summary"}]}`, newest 200, for a member who may link that repository (the Settle 2 check) | Two machines can only give one problem the same `key` if the second can see the keys the first made (section 5.17). A hash of free review prose is never the same twice | r2 uploads with the key of section 5.17's fallback; pooling then works for findings tied to a named rule and is weaker for prose |
| R2 | "Routes: sessions and Active work (s1)" and sign-off point 7 | The masked marker is the pair `"v": 1` and `"masked": 1` on each uploaded event. The native event schema has no such field today (`src/brindle/native/events.py` masks every event and writes no flag), so brindle's uploader adds `masked` after masking again | The server refuses an event without "the masked marker of the native schema", and the schema has none to check | s2 sends the field from its first build; nothing waits |
| R3 | "Settle 11" and sign-off point 1 | The final run's report uses this document's use-case ids (`UC-01` to `UC-92`, section 1) in place of the numbers 1 to 35; server.md keeps its numbers as a second column | One list of ids across the two repositories for z1's report | z1 maps the two by title |
| R4 | "Settle 6" | The table's row "Where it works" also names the provider: the session is started on a provider whose permission decisions go through brindle's hook or its own loop; a provider brindle cannot hold to the preset is never used for it (section 5.12) | The definition both sides build to should say so; the server stores nothing new | No server change is needed for a3 to build |
| R5 | "Settle 6", the row "Never, whatever is answered" | The row says what counts as "deploy" on the machine, by pointing to section 5.12's list (commands whose words include `deploy` or `publish`; the cluster, infrastructure, image and package release commands named there; the cloud CLIs `aws`, `gcloud` and `az`), and says that anything the list misses is unmatched, so it asks the owner once and is never saved | "Deploy" names no command, so neither side can test it; the machine needs a list to deny | a3 builds to section 5.12's list; the server stores nothing new |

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
| UC-50 | "Take it" on an approved plan. **Already in the app, not built by this plan**: taking a plan is the plan-ownership work, merged on this branch (`takePlan` in `app/src/screens/Library/PlanOwnership.tsx`, in the board card's existing `footer`; its rows are `inbox_team.OWNERSHIP`), and its own tests cover it (`LibraryBoard.take.test.tsx`). The card matches the mock-up here, so z1 reports no difference for it | `backlog` | none (plan ownership, merged) | not run (covered by plan ownership's tests) |
| UC-51 | A card in Building names the session building it; the name opens that session's row in Active work | `backlog`, `active-work` | r2 | J3 |
| UC-52 | The board's five-step "Try it": reject Maya's request with a reason (UC-49), move the nightly check to the top of Approved (UC-46), ask Jon to take the billing plan (UC-48), see his answer come back (UC-48). Step five, taking the top plan, is UC-50: already in the app through plan ownership, so the journey does not build it and z1 lists no difference | `backlog` | r2, l2 | J3 |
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
| UC-64 | The Slack card in Settings::Integrations connects and disconnects; a link per channel | `slack` | b2 | J5 |
| UC-65 | In a native session's drawn view, a teammate's note is a card "Told by @maya" that stays in view when its turn folds; the folded line notes what the supervisor did after the note | `session` view | s3; s2 for the sender | J2 |
| UC-66 | In a Claude Code session (the terminal form), a teammate's note arrives as one delivered line tagged with the sender | `session` view | s2 | J2 |
| UC-67 | A channel whose linked repository has no sessions of David's (`# billing`) shows Active work's empty line | `channel`, `active-work` | s3 | J2 |
| UC-68 | Under Outside agents in Settings::Organization, each agent's row shows its grants for chat, Library, rules and learnings (none, read, or read and propose) | `org-settings` | a3 | J4 |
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
| UC-91 | With the org's work-requests setting off (the default), an agent's work request is refused and nothing reaches the Inbox; switched on in Settings::Organization, it arrives | `org-settings`, `inbox` | a3; r2 for the switch | J4 |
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
| Outbox | The `plan_outbox` table in `src/brindle/db.py` and `writing`, `deliver`, `acknowledge` in `src/brindle/plan_outbox.py` | Generalised with a kind, so a chat send is one more kind of item. No new outbox. The plan path's own queries, including `drain_pending` in `src/brindle/pro/shared_reader.py` (the daemon's shared-plan sync pass), are filtered to `kind='plan'` (section 5.5) |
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
| Ask for access | `request_access` in `src/brindle/pro/shared_reader.py`, served at `POST /v1/shared-designs/{doc_id}/access-requests` (`src/brindle/daemon/routes_visuals.py`) and called by the app as `client.writeSharedDesign(doc, "access-requests", { role })`, as `app/src/screens/Session/Visuals/AccessRequest.tsx` does; the author's Inbox row is the existing `access_requested` (`src/brindle/inbox_team.py`, `InboxQueue.tsx`) | Reused as it is: no chat route, no new Inbox kind. The Library's request takes a role (`comment` or `edit`) and no reason, so the card asks for `comment`, the least that lets a member read the item, and asks for no reason |
| Attachments | `Attachment` and the drop handling in `app/src/api/attachments.ts`; `mask` in `src/brindle/redact.py` | Text attachments masked before upload |
| A supervisor's attachment | The org policy in `src/brindle/org_permissions.py`; a permission kind in `src/brindle/permissions.py`; the native tool list in `src/brindle/native/tools.py` | Not posted until the owner or the policy allows it |
| Decisions shared to the Library | Decisions in `src/brindle/knowledge.py`; the generalised outbox (`plan_outbox.py`) | |
| Ask a teammate | `Card` in `app/src/screens/Library/LibraryBoard.tsx`, already an `<article>` with a `footer` prop, where the plan-ownership controls (`PlanOwnership.tsx`, Take it included) already render | l2 adds Ask a teammate to the existing footer, beside the ownership controls; `Card` itself does not change shape. **New** `app/src/components/ReasonForm.tsx` (reject with a reason), extracted from the inline reason input of the admin release in `app/src/screens/Library/PlanOwnership.tsx`, which then uses it; shared later with a3 |
| Composer's add control | `Composer.tsx` (c1) | |
| Inbox rows | none | l2 adds no Inbox kind: an access request is the existing `access_requested` row, and a supervisor's attachment waits on the existing permission card (5.16) |

### r2: rules, settings and the board

| Part | Extends | Notes |
|---|---|---|
| Team rules | `DecisionCard` and `RecordForm` in `app/src/screens/Knowledge/KnowledgeScreen.tsx`, extended with actions, author and scope; the rail in `app/src/components/LibraryRail.tsx`; `KnowledgeView` in `routes.ts` | **New** `app/src/screens/Knowledge/TeamRules.tsx` for its own list (the person's decision: the lists stay separate) |
| Suggestion card | The shared card in `MessageRow`; learned rules in `src/brindle/learned_rules.py` | |
| Rules index push and reach | `src/brindle/pro/org_profiles.py` (org packs); `load_rule_packs` in `src/brindle/profiles.py` stays the one assembly point | Team rules arrive as an org-scoped pack |
| Chat switches and admin limits | `Organization` in `app/src/screens/Settings/Organization.tsx` (`choices`, `display`, `OrgSettingName` in `client.ts`); `src/brindle/daemon/org_settings.py` | Data-driven entries |
| Board order and links | `Card` in `LibraryBoard.tsx`; `newestFirst` in `libraryStages.ts` | The stored order replaces newest-first inside a column; the order is saved through `ChatApi.put_order` (section 5.2), the only place a chat route's path is written. Drag-and-drop is the app's first; arrows are the keyboard path |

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
- `src/brindle/pro/shared_reader.py` (review round 1: `drain_pending` filtered to `kind='plan'`, section 5.5)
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
- `src/brindle/pro/chat_link.py` (part c: its own `ChatApi` methods, section 5.2)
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
- `app/src/test/fakeDaemon.ts` (part b: the chat routes for the app's tests)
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
- `app/src/store/store.ts` (review round 1: the `chat_read` and `chat_me` actions, section 5.7)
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
- `src/brindle/pro/chat_link.py` (part c: its own `ChatApi` methods, section 5.2)
- `app/src/screens/Inbox/InboxQueue.test.tsx`
- `app/src/screens/Inbox/notify.test.ts`
- `app/src/screens/Chat/ChatMarks.test.tsx` (new; part b: c2's one test)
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
- `src/brindle/chat_verbs.py` (new; part b: the one function behind each of the seven verbs)
- `src/brindle/plan_outbox.py`
- `src/brindle/daemon/routes_chat.py`
- `src/brindle/service/dto.py`
- `src/brindle/pro/chat_link.py` (part c: its own `ChatApi` methods, section 5.2)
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
- `app/src/screens/Chat/ActiveWork.test.tsx` (new; part b: s3's "checks also")
- `scripts/team_chat_e2e.py` (section J2)

**l2**
- `app/src/screens/Chat/MessageRow.tsx`
- `app/src/screens/Chat/LibraryCard.tsx` (new)
- `app/src/screens/Session/Chat/Composer.tsx`
- `app/src/screens/Library/LibraryBoard.tsx`
- `app/src/screens/Library/libraryStages.ts`
- `app/src/components/ReasonForm.tsx` (new)
- `app/src/screens/Library/PlanOwnership.tsx` (review round 1: its admin-release reason input becomes `ReasonForm`)
- `app/src/api/attachments.ts`
- `app/src/api/client.ts`
- `src/brindle/redact.py`
- `src/brindle/org_permissions.py`
- `src/brindle/permissions.py`
- `src/brindle/native/tools.py`
- `src/brindle/plan_outbox.py`
- `src/brindle/knowledge.py`
- `src/brindle/daemon/routes_chat.py`
- `src/brindle/service/dto.py` (part b: l2's routes have DTOs)
- `src/brindle/chat_verbs.py` (part b: the `files` argument and its permission ask)
- `src/brindle/pro/chat_link.py` (part c: its own `ChatApi` methods, section 5.2)
- `tests/test_redact.py`
- `tests/test_knowledge.py`
- `tests/test_chat_library.py` (new; part b: l2's one test)
- `scripts/team_chat_e2e.py` (section J3)

The Phase 0 review, round 1, took `app/src/screens/Inbox/LibraryRows.tsx`,
`app/src/screens/Inbox/InboxQueue.tsx` and `src/brindle/pro/share_access.py` out of l2's list:
Ask for access reuses the existing `request_access` path and its `access_requested` Inbox row
(section 2), so l2 has no Inbox row, no access-request route and no change to
`share_access.py`, which never held an access request.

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
- `src/brindle/daemon/routes_chat.py` (part b: the board order and suggestion routes)
- `src/brindle/service/dto.py` (part b: their DTOs)
- `src/brindle/pro/chat_link.py` (part c: its own `ChatApi` methods, section 5.2)
- `src/brindle/chat_verbs.py` (part c: the rules and learnings areas of `team_propose`, in a function of its own)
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
- `src/brindle/service/sessions.py` (part b: `start` takes the preset and records it before the session's first process starts)
- `src/brindle/pro/session_log.py` (part b: the status pass reports `request` and `preset`; review round 1: it stops a session whose preset entry is missing)
- `src/brindle/daemon/routes_chat.py`
- `src/brindle/service/dto.py`
- `src/brindle/pro/chat_link.py` (part c: its own `ChatApi` methods, section 5.2)
- `tests/test_permissions.py`
- `tests/test_work_requests.py` (new; part b: a3's one test)
- `scripts/team_chat_e2e.py` (section J4)

Part b took `src/brindle/spawn.py`, `src/brindle/daemon/routes_actions.py` and
`tests/test_spawn.py` out of a3's list: the preset is enforced inside the one permission
decision, not where a process is launched, and it is not one of the person's own presets, so
the Settings route that picks one does not change (section 5.12).

**b2**
- `app/src/screens/Settings/Integrations.tsx`
- `app/src/screens/Settings/Integrations.test.tsx`
- `app/src/screens/Chat/Slack.test.tsx` (new; part b: b2's one test)
- `app/src/screens/Chat/ChannelHeader.tsx`
- `app/src/screens/Chat/MessageRow.tsx`
- `app/src/api/client.ts`
- `src/brindle/daemon/routes_chat.py`
- `src/brindle/service/dto.py`
- `src/brindle/pro/chat_link.py` (part c: its own `ChatApi` methods, section 5.2; a `conv` event reads the conversation again)
- `scripts/team_chat_e2e.py` (section J5)
- `src/brindle/chat_cache.py` (`keep_conv`: a `Conv` kept on the cached row; decisions.md, "b2: the Slack connection read")
- `app/src/store/chat.ts` (`ChatConvDTO.slack_channel`)
- `tests/test_chat_link.py`
- `tests/test_routes_chat.py`

**z1** (brindle side)
- `docs/design/team-chat/e2e-report.md` (new)
- `scripts/team_chat_e2e.py`
- `app/e2e/chat.e2e.ts`
- `src/brindle/chat_stub.py` (deleted; part c creates it, section 8)
- `app/src/chatStub.ts` (deleted; part c creates it)
- `app/src/test/teamChat.ts` (deleted; part c creates it)
- `tests/conftest.py` and `pyproject.toml` (the `team_chat` marker and its deselection come out)
- `tests/test_team_chat_check.py` (part c creates it; z1 adds the final case)
- `tests/test_routes_chat.py` (one function: with Team chat off nothing is reachable)

**d2, part c** (the scaffold; not a build card, listed so every shared file has an owner)
- `src/brindle/chat_stub.py` (new), `app/src/chatStub.ts` (new), `app/src/test/teamChat.ts` (new)
- `scripts/team_chat_check.py` (new), `tests/test_team_chat_check.py` (new)
- `pyproject.toml` (one line in `markers`), `tests/conftest.py` (the deselection)
- every file marked (new) above, as a stub, and every named test of section 7, marked

### 3.1 Shared files: merge order and regions

The default merge order is the build order: **f3 → c1 → c2 → s2 → s3 → l2 → r2 → a3 → b2 → z1**.
b2 (Track B) may merge any time after c2, and a3 (Track A) any time after c2 and its server cards,
provided each keeps to its region below; whichever card merges second rebases. Where a region is
named, the later card adds its own new file and touches the shared file only at the named place.

| File | Cards, in order | Region split |
|---|---|---|
| `app/src/screens/Inbox/InboxQueue.tsx` | c1 → c2 → a3 | c1: only the `Avatar`, `Msg` and `Thread` helpers (to `PersonAvatar`, `MessageRow`, `ReplyBox`). c2: the queue, filter row, headings and the kind dispatch. a3: one case in the kind dispatch; its row lives in `WorkRequestRow.tsx`. (l2 has no Inbox row: an access request is the existing `access_requested`) |
| `app/src/screens/Settings/Organization.tsx` | r2 → a3 | r2: the chat switches and admin limits in the settings list. a3: one line below the list mounting `OutsideAgents.tsx` |
| `app/src/screens/Library/LibraryBoard.tsx` | l2 → r2 | `Card` is already an article with a `footer` prop holding the plan-ownership controls. l2: Ask a teammate in that footer, beside them. r2: the arrows and drag handlers in that footer, and the column sort |
| `app/src/screens/Session/Chat/ChatBox.tsx` | c1 only | c1 splits it into `Composer.tsx` and the session wrapper. l2's add control goes in `Composer.tsx` (c1 → l2), so l2 does not change `ChatBox.tsx` |
| `src/brindle/db.py` | f3 → c1 → s2 | Each card appends its tables at the end of `SCHEMA` under a `-- team chat: <card>` comment, and its migration as its own `_migrate_*` method called from `_migrate`. The tables are in section 5.4: f3 creates the cache and the `kind` column of the outbox, c1 the full-text table, s2 `chat_sessions` |
| `src/brindle/plan_outbox.py` | f3 → s2 → l2 | f3 generalises the outbox (the kind) and filters every plan query to `kind='plan'`, with `drain_pending` in `shared_reader.py` (f3 only). s2 and l2 add their kinds and change no shared code |
| `src/brindle/redact.py` | l2 only | s2 uploads events that are already masked when written and imports `mask` unchanged; l2 adds masking for text attachments |
| `app/src/components/Sidebar.tsx` | c1 → c2 | c1: the Channels and Direct messages groups. c2: their marks |
| `app/src/screens/Session/Visuals/Mentions.tsx` | c2 → s3 | c2: grouped rows and handles. s3: the supervisor rows |
| `app/src/screens/Session/Native/Conversation.tsx` | c1 → s3 | c1: extracts the report card, no change in behaviour. s3: the "told" card and the read-only prop |
| `app/src/screens/Chat/MessageRow.tsx` | c1 → c2 → l2 → r2 → a3 → b2 | `MessageRow` dispatches on a message's kind; each later card adds one case and keeps its markup in its own file (`LibraryCard.tsx`, `RuleSuggestion.tsx`, the work-request card) or one tag (b2) |
| `app/src/screens/Chat/ChannelHeader.tsx` | c1 → c2 → s3 → b2 | One control each: mute (c2), Active work (s3), the Slack mark (b2) |
| `app/src/store/chat.ts` | c1 → c2 | c2 adds read markers and counts |
| `app/src/store/store.ts` | c1 → c2 | c1: the `chat` field of `AppState`, the call to `reduceChat` and the first five chat actions in `Action`. c2: the `chat_read` and `chat_me` actions, on lines of their own after c1's (section 5.7) |
| `app/src/routes.ts` | c1 → c2 → s3 → r2 → a3 | Each adds its own union members, tab or view, on lines of its own |
| `app/src/App.tsx` | c1 → s3 → a3 | One `case` each in the screen switch |
| `app/src/api/client.ts` | c1 → c2 → s3 → l2 → r2 → a3 → b2 | Methods appended in a block per card |
| `src/brindle/service/dto.py` | c1 → c2 → s2 → l2 → r2 → a3 → b2 | DTO classes appended in a block per card |
| `src/brindle/daemon/routes_chat.py` | c1 → c2 → s2 → l2 → r2 → a3 → b2 | A section per card, each with its own `ROUTES` entries; `app.py` registers the module once (c1) |
| `src/brindle/daemon/api-schema.json`, `app/src/api/schema.ts` | c1 → c2 → s2 → l2 → r2 → a3 → b2 | Generated. Never merged by hand: the later card regenerates both after it rebases (`npm --prefix app run gen:api`) |
| `src/brindle/native/tools.py` | s2 → l2 | s2: the seven verbs. l2: the `files` argument of `team_post_message` and its permission ask |
| `src/brindle/permissions.py` | l2 → a3 | l2: the attachment permission kind. a3: the restricted preset |
| `src/brindle/chat_cache.py` | f3 → c1 → b2 | c1 adds the full-text table's writes; b2 adds `keep_conv` at the end of the module |
| `src/brindle/pro/chat_link.py` | f3 → c1 → c2 → s2 → l2 → r2 → a3 → b2 | f3: the link, the transport and its own `ChatApi` methods. Each later card fills only its own `ChatApi` methods of section 5.2, which part c stubbed under a `# <card>` comment in the class |
| `src/brindle/pro/session_log.py` | s2 → a3 | s2: the uploader. a3: two fields in the status body and the preset check, in a function of its own |
| `scripts/team_chat_e2e.py` | f3 → c2 → s3 → l2 → r2 → a3 → b2 → z1 | One section per journey |
| `src/brindle/chat_stub.py`, `app/src/chatStub.ts`, `app/src/test/teamChat.ts` | d2 part c → z1 | Part c creates them; no build card edits them (a card only removes its own uses); z1 deletes them |
| `tests/conftest.py`, `pyproject.toml` | d2 part c → z1 | Part c adds the `team_chat` marker and its deselection; z1 removes both. No build card touches either |
| `tests/test_team_chat_check.py` | d2 part c → z1 | Part c: the card table matches this document. z1: the final case |
| `scripts/team_chat_check.py` | d2 part c only | A card that changes its own file list changes its entry in the table at the top, on its own lines |
| `app/src/screens/Library/libraryStages.ts` | l2 → r2 | l2: the footer action's helper for a card. r2: the stored order and the column sort |
| `app/src/screens/Session/Chat/Composer.tsx` | c1 → l2 | c1 creates it with an empty `addSlot`. l2 fills the slot from its own code and changes `Composer.tsx` only where the slot is rendered |
| `src/brindle/chat_verbs.py` | s2 → l2 → r2 | s2: the seven functions, `team_propose` dispatching on its area. l2: the `files` argument of `team_post_message` and the Library area of `team_propose`, each in its own function (`post_files`, `propose_library`). r2: the rules and learnings areas (`propose_rules`) |
| `app/e2e/chat.e2e.ts` | c2 → z1 | c2 writes the journey. z1 adds the cases for the cards built after c2, appended |
| `tests/test_routes_chat.py` | c1 → z1 | z1 appends one function (chat off) |
| `app/src/test/fakeDaemon.ts` | c1 only | c1 adds the chat routes it needs. Later cards' tests pass a fake `client` to their component and do not change it |
| Other test files | one card each | Every other test named in section 7 lives in a file only its own card changes; a card that changes another card's source file puts its test in its own file |

Files another session holds: the plan-ownership session's pull request 640 (open; decisions.md
D-44) changes these files of the lists above: `pyproject.toml`,
`app/src/screens/Library/libraryStages.test.ts`, `app/src/screens/Library/libraryStages.ts`,
`app/src/screens/Library/LibraryBoard.tsx`, `app/src/screens/Library/PlanOwnership.tsx`,
`app/src/screens/Inbox/InboxQueue.tsx`, `app/src/screens/Inbox/InboxQueue.test.tsx`,
`app/src/screens/Inbox/items.ts`, `app/src/screens/Inbox/queue.ts`,
`app/src/screens/Inbox/notify.ts`, `app/src/api/client.ts`, `src/brindle/agents.py`,
`src/brindle/daemon/app.py`, `src/brindle/db.py`, `src/brindle/inbox_team.py`,
`src/brindle/pro/auth.py`, `src/brindle/service/dto.py`, `src/brindle/service/inbox.py`,
`src/brindle/sessions.py`, `tests/test_inbox_team.py`, and the generated
`src/brindle/daemon/api-schema.json` and `app/src/api/schema.ts`. Its branch is merged into the
Team chat session branch, so chat's edits come after its own (D-44). No other open branch
changes a file above at the time of writing; the supervisor re-checks with `who_is_working`
before each assign.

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

Everything a brindle card builds to. A name in `code` that is a route under `/orgs/…/chat/…`, a
shape such as `ConvRow`, `Message`, `Send`, `Event`, `Notice`, `Request` or `Work`, or an error
code such as `chat_off`, is server.md's and is defined there, in the section named beside it.
This document does not repeat those definitions; where brindle adds a field of its own, it says
so. A route under `/v1/chat/…` is the local daemon's and is defined here.

### 5.1 Conventions

| Subject | Rule |
|---|---|
| Who talks to the server | Only the daemon. The app calls the local daemon (`/v1/chat/…`) and listens on the existing `WS /v1/events`. A supervisor's tools run in its own process and call the daemon, never the server |
| Server base | server.md, "Conventions for every route". Calls go through `auth.authed` (`src/brindle/pro/auth.py`) with the session `analysis_docs._session` gives, as the Library's calls do |
| Device id | `chat_cache.device_id()` (f3): the first 32 hex characters of the SHA-256 of the install's Ed25519 public key (`public_key` in `src/brindle/pro/audit_chain.py`). Sent as `X-Brindle-Device-Id` on every chat call through `authed`'s `headers`, and registered once per sign-in with `PUT …/chat/device` (server.md, "Routes: bootstrap, profile, devices (f1)") with the same key in base64. No new secret is made |
| Repository address | `chat_cache.repo_address(repo_root)` (f3): `normalize_remote` (`src/brindle/pro/orgkey.py`) of the origin remote, then the whole string in lower case. It is sent only when it matches the pattern in server.md, "Settle 2"; a repository with no remote, or one that does not match, has no address, and its sessions send nothing to chat (they behave as private) |
| Server calls never run on the daemon's event loop | Each runs in a worker thread (`asyncio.to_thread`), under the client's own limit (`auth.TIMEOUT`, 15 seconds). A local route that reads what the cache holds answers from the cache; a local route that writes something the outbox carries puts it there and answers at once. Every other local route waits on one server call, in a worker thread under `auth.TIMEOUT`: the routes marked **waits** in 5.6, listed in 6.12 |
| One fetch per conversation | At most one catch-up fetch is in flight per conversation, and at most four conversations catch up at once (section 5.3) |
| Errors to the app | `ServiceError` (`src/brindle/service/errors.py`) with the server's code where there is one: `chat_off`, `not_a_member`, `repo_denied`, `no_grant`, `owner_not_member`, `handle_taken`, `tag_taken`, `request_settled`, `conflict`, `chat_busy`, `preset_required`, `answer_path_reserved`, `device_required`. A local route that is not built answers 501 `not_built` (section 8) |
| Busy server | On `chat_busy` the outbox waits the time the server's reply names and sends the same row again, with the same idempotency key. Nothing else is sent again automatically |
| Off means off | When the bootstrap answers `chat_off` or `entitlement_required`, the link stops, every `/v1/chat/…` route but `GET /v1/chat` answers 403 `chat_off`, the verbs are not registered, the sidebar shows no chat groups, and the cache is deleted (section 5.15). A network error or a 5xx is not "off": the state is unknown, nothing is deleted, and the link tries again with backoff |
| Clock | Every timer in `chat_link.py`, `chat_cache.py` and `session_log.py` takes an injected clock, as `live_docs.Manager` does, so unit tests use a fake one |

### 5.2 The client's view of each server contract

Each row is one function of the daemon, the server contract it calls (by server.md's section),
and what it keeps. The functions marked `ChatApi` are methods of one class in
`src/brindle/pro/chat_link.py`, the only place a chat route's path is written.

| Function | Card | server.md | Keeps or returns |
|---|---|---|---|
| `ChatApi.bootstrap()` | f3 | "Routes: bootstrap, profile, devices (f1)": `GET …/chat` | `settings`, `me`, every `ConvRow`, `delivery`; writes `chat_convs` and `chat_person` |
| `ChatApi.register_device()` | f3 | same: `PUT …/chat/device` | nothing; once per sign-in and key |
| `ChatApi.person_events(after)` | f3 | same: `GET …/chat/me/events` | applies each `PersonEvent` (`read`, `inbox`, `member`, `request`, `profile`) |
| `ChatApi.events(conv, after, limit)` | f3 | "Routes: messages (f1)": `GET …/events` | `events`, `head`, `floor`, `more` |
| `ChatApi.subscribe` (the link) | f3 | "Routes: delivery (f2)" and "The thin event" | thin events only; a thin event carries no content and is never shown |
| `ChatApi.send(conv, Send)` | f3 | "Routes: messages (f1)": `POST …/messages` | `id`, `seq`, `duplicate`, `notices`; called only by the outbox |
| `ChatApi.page(conv, before, limit)`, `around`, `thread` | c1 | same: the three read routes | a page of `Message`, written to the cache; `page` is used when the person scrolls above what the cache holds; `thread(conv, root, after)` fills a thread when it is opened (5.4: a channel's log holds only the `thread` pointer); `around(conv, seq, 0)` re-reads the target of an `edit` event, whose event carries no text, and the cache takes the new text |
| `ChatApi.edit`, `delete_message` | c1 | same: `PATCH` and `DELETE` | through the outbox (no `idempotency_key`: the server's `EditMessage` takes none) |
| `ChatApi.conversation(conv)` | c1 | "Routes: conversations and members (f1)": `GET …/conversations/{conv}` | the `Conv` with its `version`, which `ConvRow` lacks; read for a change's `if_version` when the app has none (5.6) |
| `ChatApi.create_conv`, `patch_conv`, `members`, `add_member`, `remove_member`, `set_links` | c1 | "Routes: conversations and members (f1)" | the `Conv`, its `version` kept on the cached row; `set_links` first sends `POST …/chat/repos` for addresses the server has not seen |
| `ChatApi.people(q, conv)` | c1 | "Routes: bootstrap, profile, devices (f1)": `GET …/chat/people` | the picker's rows, not cached |
| `ChatApi.search(args)` | c1, s2 | "Routes: outside agents (a1, a2)": `POST …/chat/search`, and "Settle 3" | hits for the areas the device cache does not hold |
| `ChatApi.set_read`, `set_prefs`, `set_me` | c2 | "Routes: conversations and members (f1)": `PUT read`, `PUT prefs`; `PUT …/chat/me` | through the outbox; the cache is updated at once |
| `ChatApi.session_status(session, body)` | s2 | "Routes: sessions and Active work (s1)": `PUT …/sessions/{session}` | `tag`, `expires_at`, `session_conv` in `chat_sessions` |
| `ChatApi.rename_tag`, `work(conv)` | s2 | same | the `Work` lists, not cached |
| `ChatApi.log_append`, `log_read`, `log_delete` | s2 | same: the three log routes | the upload cursor in `chat_sessions.uploaded_seq`; a read page goes to the app unchanged |
| `ChatApi.upload_file`, `file`, `library_links` | l2 | "Routes: files and Library links (l1)" and "Settle 5" | the file id; bytes in the cache folder |
| `ChatApi.settings`, `put_settings` | r2 | "Routes: settings, rules, findings, order (r1)" | not cached beyond the bootstrap's `settings` |
| `ChatApi.order`, `put_order` | r2 | same: `GET` and `PUT …/order` | the three columns and `version` |
| `ChatApi.push_index`, `findings`, `decide` | r2 | same, and "Settle 7" | section 5.17 |
| `ChatApi.requests`, `request`, `act`, `send_request` | a3 (s2 for `send_request`) | "Routes: work requests (f1)" and "Work requests: state by action by caller" | `Request`; `act` and `send_request` go through the outbox |
| `ChatApi.agents`, `create_agent`, `patch_agent`, `rotate_agent`, `revoke_agent` | a3 | "Routes: outside agents (a1, a2)" | `Agent`; the token is passed to the app once and never stored |
| `ChatApi.slack_*` | b2 | "Settle 8" | the address to open, or the link state |

The hosted endpoint, the MCP and A2A mounts and the agent token routes are never called by
brindle: a member's supervisor uses the local verbs of section 5.10.

### 5.3 The chat link and sequence resume (f3)

`src/brindle/pro/chat_link.py` holds `ChatApi` (above) and `ChatLink`, one per daemon, started
by `start_chat_link(state)` in `src/brindle/daemon/lifecycle.py` beside `start_live_docs`, kept
as `state.chat_link`, and stopped in the same place the live docs manager is stopped.

- **Transport.** `ChatLink` takes a `Transport` and gets a `Connection` (the two protocols in
  `src/brindle/pro/live_docs.py`), so tests pass a fake. The real one, `ChatTransport`, opens
  the address the bootstrap's `delivery` gives with `WsConnection.open` and the token of
  `_bearer` (both in `live_docs.py`; f3 moves nothing, it imports them). The messages are the
  ones server.md fixes in "Routes: delivery (f2)" for both delivery modes; the link has one
  code path for the two.
- **Subscriptions.** One for the person (`/p/<sub>`) and one per conversation in the
  bootstrap. A `member` person event adds or drops one. `ChatLink.subscribed` holds the
  conversations the socket confirmed (`subscribe_success`), emptied on a drop.
- **Reconnecting.** On a drop the link waits through `live_docs.BACKOFF` in turn and connects
  again. A refusal with a reason the server names (`chat_off`, the caps' close code) is not a
  drop: the link stops and checks again when the account's status changes or after five
  minutes. It never marks chat "unsupported until restart" (the behaviour of
  `Manager.prepare` is not copied).
- **Resume.** For each conversation the cache keeps `have`, the highest sequence such that
  every event at or below it is applied, and `head`, the highest it has heard of. After a
  connect the link reads the bootstrap, and for each conversation with `head > have` it
  catches up; then it reads the person log from its stored cursor.
- **Catch-up.** `events(conv, after=have, limit=100)` in a loop while `more`. Each page is
  applied in sequence order in one SQLite transaction that also moves `have`; an event at or
  below `have` is skipped, so an event that arrives twice (once pushed, once fetched) is
  applied once. A thin event with `seq == have + 1` still triggers a fetch, because the thin
  event has no content.
- **One in flight.** A conversation that is catching up is in a set; a thin event for it only
  raises `head`, and the loop runs until `have == head`. Four conversations at most catch up
  at once; the others wait in order of their newest event.
- **Floor.** When `floor` rises, rows below it are deleted and `have` is at least `floor - 1`.
- **Removal.** A `member` event that drops the device's person, a conversation missing from a
  later bootstrap, or `ended_at` set, deletes the conversation's cache before anything else is
  fetched (section 5.15); a 404 or `not_a_member` on a fetch does the same.
- **Telling the app.** After each transaction that changed something, one `chat.changed` bus
  event (section 5.7).

### 5.4 The device cache (f3, c1, s2)

Tables in brindle's one SQLite file (`SCHEMA` in `src/brindle/db.py`); reads and writes are in
`src/brindle/chat_cache.py`, the only module that names them.

| Table | Card | Columns | Notes |
|---|---|---|---|
| `chat_convs` | f3 | `org`, `conv`, `type`, `row` (the `ConvRow` as JSON), `have`, `head`, `floor`, `read_seq`, `mentions`, `muted`, `follow`, `ended_at`; key (`org`, `conv`) | `type` is free text with no check, so a new type needs no schema change (section 5.14). c1 keeps the `version` of the last `Conv` the server answered in `row` (a `ConvRow` has none; a later bootstrap keeps it) |
| `chat_messages` | f3, c1 | `org`, `conv`, `thread`, `seq`, `id`, `by_kind`, `by_sub`, `at`, `kind`, `message` (the `Message` as JSON, empty once deleted), `deleted`; key (`org`, `conv`, `thread`, `seq`) | A session log's events are rows here too, in the conversation of type `session`. `thread` (c1, one migration): 0 for the conversation's own log; a reply is cached under `thread` = its root's seq with `seq` = its `thread_seq`, so it never collides with a channel seq |
| `chat_person` | f3 | `org`, `name`, `value`; key (`org`, `name`) | `cursor` (the person log), `me`, `settings`, `delivery`, `device_registered`, `retention_days` |
| `chat_files` | f3 | `org`, `conv`, `file`, `seq`, `name`, `type`, `size`, `sha256`, `path`; key (`org`, `file`) | `path` is under the cache folder `chat/files/<org>/<conv>/` in brindle's state folder, readable by the person's account only, as brindle's other private state files are |
| `chat_fts` | c1 | an FTS5 table over a message's text, with `org`, `conv`, `thread`, `seq` unindexed | Kept in step by triggers on `chat_messages`, so it is written in the same transaction as the message; a deleted message's entry is removed in the transaction that empties it. A SQLite without FTS5 has no table and search finds nothing |
| `chat_sessions` | s2 | `root_id` (the session's root agent), `org`, `tag`, `private`, `conv`, `request`, `session_conv`, `uploaded_seq`, `status_at`; key `root_id` | One row per local session that has ever been offered to chat. The preset is not copied here: the permission store is its one record (5.12) |
| `plan_outbox.kind` | f3 | a new column, `'plan'` for every existing row | Section 5.5 |

- Text is stored as the server sent it; nothing in the cache is sealed beyond the protection
  the SQLite file already has. That is the plan's decision ("Storage and encryption").
- Search (c1) is `chat_cache.search(db, org, query, conv=None, sender=None, limit=20, *,
  after=None, before=None, thread=None)`, the search bar's channel, sender, date (epoch seconds)
  and thread (`only` replies, or `none`) filters (UC-15): an
  FTS5 match built the way `kb.search` builds its own (`src/brindle/kb.py`: the query's words,
  each quoted, joined with `OR`; c1 moves those two lines into `kb.match_expr(query)` and both
  searches call it), newest first. It finds what is in the
  cache and nothing else: a message not yet fetched is not found, which is the second half of
  c1's one test. A reply is found only once its thread was opened (below).
- **Threads** (c1). The server keeps a thread's replies in a log of their own; a channel's log
  holds only a `thread` pointer (`root`, `thread_seq`), and opening a channel reads no replies.
  On a pointer the cache records the root's reply count (`replies`) and `last_reply_at` on the
  root's row, so the channel shows "N replies" from the cache. `GET …/threads/{root}` (5.6)
  asks `ChatApi.thread` for what is past the newest reply cached, caches it under the root, and
  answers from the cache; when the server cannot be asked it answers the cached replies with
  `stale`. A reply's `edit` and `delete` events are in its thread's log and reach the cache the
  same way.
- **Edits** (c1). An `edit` event names its target and carries no text: the link re-reads the
  target (`ChatApi.around(conv, seq, 0)`) and the cache takes the new text and `edited_at`.

### 5.5 The generalised outbox (f3, s2, l2)

One table, `plan_outbox`, for every write that leaves the machine in order. f3 adds the column
`kind` and one function, and filters every plan-path query that selects rows by `owner` (and
`doc`) to `kind='plan'`, so no plan code ever reads or changes a chat row. On this branch they
are:

| Query | Where | Change |
|---|---|---|
| `_unclaimed_matches`: the `sent` rows' `thread_item` for a parent | `src/brindle/plan_outbox.py:86` | `AND kind='plan'` |
| `_read_for_delivery`: the `UPDATE … state='refused', code='forbidden'` and the receipts `SELECT` | `src/brindle/plan_outbox.py:99`, `:103` | `AND kind='plan'` on both |
| `deliver`: the `waiting` and `unconfirmed` rows of a doc | `src/brindle/plan_outbox.py:134` | `AND kind='plan'` |
| `_items`: the receipts a design read returns | `src/brindle/plan_outbox.py:230` | `AND kind='plan'` |
| `acknowledge`: the Sent window | `src/brindle/plan_outbox.py:248` | `AND kind='plan'` |
| `drain_pending`: every doc with a `waiting` row, on the daemon's shared-plan sync pass | `src/brindle/pro/shared_reader.py:272` | `AND kind='plan'`. Without it every chat, session, request, file and decision row (doc `<org>/<conv>`) would be handed to the plan `_deliver` |
| The `attempted` migration's `UPDATE … WHERE state='waiting'` | `src/brindle/db.py:2881` | None needed: it runs once, before f3's `kind` column exists, when every row is a plan row. f3's own migration adds `kind` with default `'plan'` after it |

The `INSERT` at `plan_outbox.py:128` names `kind` (`'plan'` by the column default), and the
`UPDATE … WHERE seq=?` statements (`:167`, `:190`, `:206`, `:219`, `:223`) act on a row a filtered
query already chose. f3's outbox tests assert that the plan sync pass leaves chat rows alone
(section 7).

| Field | For a chat row |
|---|---|
| `kind` | `chat` (f3: messages, edits, deletes, reads, prefs), `session` (s2: status and log), `request` (s2 sends, a3 acts), `file` (l2), `decision` (l2: a decision shared to the Library) |
| `owner` | the signed-in account's id |
| `doc` | `<org>/<conv>`; for `session`, `<org>/s/<root_id>`. Rows with the same `doc` are sent in `seq` order, one at a time, under the lock `deliver` already takes |
| `client_id` | the idempotency key: 32 hex characters, made by the app (so a double click is one row) or by the daemon |
| `tail` | the server path below the conversation: `/messages`, `/messages/<seq>`, `/read`, `/prefs`, `/requests`, `/requests/<id>/act`, `/files`, `/log`, `/status` |
| `payload` | the request body, masked with `mask_data` before it is written, as today |
| `state` | `waiting` → `sent`, or `refused` with `code` (the server's code, or `forbidden` when the member was removed) |

`plan_outbox.deliver_chat(db, owner, doc, send)` (f3):

1. Inserts the row before any send (`ON CONFLICT DO NOTHING` on `owner`, `doc`, `client_id`).
2. Under the per-`doc` lock, takes `waiting` rows in order. Each is sent with its `client_id`
   as `idempotency_key`; because the server answers a repeated key with the first result
   (`duplicate`), a row whose first send was cut off is simply sent again. The plan path's
   "unconfirmed" search for a matching thread is not needed and is not used for chat.
3. A network error stops the pass and leaves the rows `waiting`; the link's next connect, or
   the next write to the same `doc`, runs it again. A refusal the server names marks the row
   `refused` with its code and the pass goes on to the next row, except `chat_busy`, which
   stops the pass for the time the reply names.
4. A file row is sent before the message row that names it (same `doc`, lower `seq`); if the
   file is refused, the message row is refused with `file_refused` and is not sent.
5. A `sent` row's payload is emptied, as the plan path does: the text now lives in the cache.

The app sees a waiting or refused row as a `ChatPendingDTO` on the conversation (section 5.6)
until the row's own message is in the cache; the message then shows once. The server echoes a
message's `client_id` (its idempotency key) to its sender only, so the pending row is dropped
when a cached message from this person carries its key; it is also dropped when the send (or
send-again) reply returns its seq, since the row is then `sent` and no longer pending, which is
right even for a server without the echo. That is the first half of c1's one test.

### 5.6 Routes between daemon and app

All in `src/brindle/daemon/routes_chat.py`, registered once in `src/brindle/daemon/app.py` as
`*CHAT_ROUTES`. Each handler is a plain function wrapped by `_endpoint`
(`src/brindle/daemon/routes_actions.py`), as the routing-goal routes are. Request and reply
bodies are DTOs in `src/brindle/service/dto.py`, so the API schema check covers them.

| Route | Card | Body | Reply |
|---|---|---|---|
| `GET /v1/chat` | c1 | | `ChatStateDTO` |
| `GET /v1/chat/conversations/{conv}/messages?before=&after=&limit=` | c1 | | `ChatPageDTO` |
| `GET /v1/chat/conversations/{conv}/threads/{root}?after=` | c1 | | **waits** (filling the thread, 5.4): `ChatPageDTO` from the cache; `stale` when the server could not be asked |
| `POST /v1/chat/conversations/{conv}/messages` | c1 | `ChatSendDTO` | 202 `ChatPendingDTO` |
| `PATCH /v1/chat/conversations/{conv}/messages/{seq}` | c1 | `{"text", "root"?}` (`root` for a reply in a thread) | 202 `ChatPendingDTO` |
| `DELETE /v1/chat/conversations/{conv}/messages/{seq}?root=` | c1 | none (`root` for a reply in a thread) | 202 `ChatPendingDTO` |
| `POST /v1/chat/conversations` | c1 | `{"type", "name"?, "visibility"?, "members": [Who]}` | **waits**: `ChatConvDTO` (there is no conversation to show until it exists); the daemon caches it from the reply, so its creator can send to it at once (D-92) |
| `PATCH /v1/chat/conversations/{conv}` | c1 | `{"name"?, "topic"?, "state"?, "if_version"?}` | **waits**: `ChatConvDTO`, or 409 `conflict` with `conversation` (below) |
| `GET /v1/chat/conversations/{conv}/members` | c1 | | **waits**: `{"members": [ChatMemberDTO]}` |
| `POST /v1/chat/conversations/{conv}/members` | c1 | `{"add": [Who], "notify_seq"?}` (`notify_seq`: the message whose mention offered the add, UC-22; server.md's field) | **waits**: `{"members": [ChatMemberDTO]}` |
| `DELETE /v1/chat/conversations/{conv}/members/{sub}` | c1 | | **waits**: `{"members": [ChatMemberDTO]}` |
| `PUT /v1/chat/conversations/{conv}/links` | c1 | `{"repos": [repo_root], "if_version"?}` | **waits**: `ChatConvDTO`, or 409 `conflict` with `conversation`; the daemon turns each root into its address (5.1) |
| `GET /v1/chat/people?q=&conv=` | c1 | | **waits**: `{"people": [ChatPrincipalDTO]}` (not cached) |
| `GET /v1/chat/repos` | c1 | | `{"repos": [ChatRepoDTO]}` (local, no server call): each checkout of this machine's with a chat address, and the address (UC-70's suggested channel, D-93) |
| `GET /v1/chat/search?q=&conv=&sender=&limit=` | c1 | | `{"hits": [ChatHitDTO], "source": "device"}` |
| `DELETE /v1/chat/outbox/{client_id}` and `POST /v1/chat/outbox/{client_id}/send` | c1 | | `{"removed": true}` or 202 `ChatPendingDTO`: discard a refused row, or send it again |
| `PUT /v1/chat/conversations/{conv}/read` | c2 | `{"seq", "root"?}` (`root`: a thread's read marker) | `ChatConvDTO` |
| `PUT /v1/chat/conversations/{conv}/prefs` | c2 | `{"muted"?, "follow"?}` | `ChatConvDTO` |
| `PUT /v1/chat/me` | c2 | `{"handle"?, "notify"?, "pause_until"?, "told_notify"?}` | **waits**: `ChatMeDTO` (a taken handle must be refused before it is shown) |
| `GET /v1/chat/conversations/{conv}/work` | s2 | | **waits**: `ChatWorkDTO` (not cached) |
| `GET /v1/chat/sessions/{root}` | s2 | | `ChatSessionDTO`: the person's own session's tag, private switch and state |
| `PUT /v1/chat/sessions/{root}/private` | s2 | `{"private"}` | **waits** on `log_delete` when it is `true`: `ChatSessionDTO`. The status `finish` goes through the outbox |
| `PATCH /v1/chat/sessions/{root}/tag` | s2 | `{"tag"}` | **waits**: `ChatSessionDTO`, or 409 `tag_taken` with the server's `suggest` |
| `POST /v1/chat/sessions/{root}/tell` | s2 | `{"conv", "seq", "as": "information" or "instruction"}` | `{"queued": true}`: passes a message to the person's own supervisor |
| `GET /v1/chat/sessions/{owner}/{device}/{session}/log?via=&after=` | s2 | | **waits**: `ChatLogDTO` (the server's page, unchanged) |
| `DELETE /v1/chat/sessions/{root}/log` | s2 | | **waits**: `{"deleted": true}` |
| `POST /v1/chat/conversations/{conv}/files` | l2 | an `Attachment` (`app/src/api/attachments.ts`: a path or a name with base64 data) | `ChatFileDTO`, masked and queued |
| `GET /v1/chat/files/{file}` | l2 | | the bytes, from the cache folder; **waits** only when it must fetch them once into it |
| `GET /v1/chat/library/{doc}/links` | l2 | | **waits**: `{"links": [ChatLibraryLinkDTO]}` |
| `GET` and `PUT /v1/chat/conversations/{conv}/order` | r2 | `ChatOrderDTO` with `version` | **waits**: `ChatOrderDTO`; 409 `conflict` with the current one |
| `POST /v1/chat/suggestions/{suggestion}/decide` | r2 | `{"action", "scope"?, "text"?, "conv"}` | **waits**: `{"decided", "rule"?, "committed"?}`; for scope `repo` the daemon writes the rule in the repository (section 5.17) |
| `GET /v1/chat/requests?role=&open=` and `GET /v1/chat/requests/{request}` | a3 | | **waits**: `{"requests": [ChatRequestDTO]}` or one |
| `POST /v1/chat/requests/{request}/act` | a3 | `{"action", "expect", "reason"?, "text"?, "summary"?, "repo"?}` | **waits**: the act is written to the outbox (kind `request`) and that row's delivery pass runs in a worker thread, under `auth.TIMEOUT`; the reply is the server's answer as a `ChatRequestDTO`, and `accept` also answers `{"session": root_id}` (section 5.12). A network error leaves the row waiting and answers 202 with the request as cached |
| `GET`, `POST /v1/chat/agents`; `PATCH`, `DELETE /v1/chat/agents/{agent}`; `POST …/rotate` | a3 | server.md's `Grants`, `callback_url`, `if_version` | **waits**: `ChatAgentDTO`; `POST` and `rotate` add `token`, once |
| `GET /v1/chat/slack` | b2 | | **waits**: `ChatSlackDTO` `{"connected", "team", "connected_by", "connected_at", "user_linked"}` (the server's `GET …/chat/slack`; decisions.md, "b2: the Slack connection read") |
| `POST /v1/chat/slack/connect`, `DELETE /v1/chat/slack` | b2 | | **waits**: `{"url"}` or `{"disconnected": true}`; a disconnect clears every cached channel's Slack link, as the server removes them |
| `PUT` and `DELETE /v1/chat/conversations/{conv}/slack` | b2 | `{"slack_channel"}` (the Slack channel's id) | **waits**: `ChatConvDTO`, with `slack` and `slack_channel` `{"id", "name"}`; the server's answer, `{"conversation": Conv}`, is kept on the cached row |
| `POST /v1/chat/slack/users/link`, `DELETE /v1/chat/slack/users/me` | b2 | | **waits**: `{"url"}` or `{"unlinked": true}` |

**Versioned changes** (c1). The server changes a conversation only from the version the caller
read (`if_version`), and a `ConvRow` carries no version. The app sends the `if_version` it was
showing whenever it knows one (`ChatConvDTO.version`, kept from the last `Conv` the server
answered); only when it has none does the daemon read the current one first
(`ChatApi.conversation`). A change that lost to another member's is answered 409 `conflict`
with `conversation`, the `ChatConvDTO` as it is now, so the app can show what changed; the
daemon never retries it.

**Who** (c1). The app names a person or a team to add; the server's other `Who` kinds (`role`,
`author`) are passed through where the server sends them and shown generically, never breaking
a list.

Ask for access on a Library card is not a chat route: the app calls the existing
`POST /v1/shared-designs/{doc_id}/access-requests` with `{"role": "comment"}` (section 2, l2).

The chat switches in Settings::Organization (r2) are not new routes: they save through the
existing `PUT /v1/org-settings` (`src/brindle/daemon/org_settings.py`), which r2 teaches the
chat setting names and which forwards them to the server's chat settings route.

**DTOs** (fields; every one a `_DTO` subclass, optional unless marked).

| DTO | Fields |
|---|---|
| `ChatStateDTO` | `on` (required), `why_off`, `link` (`"live"`, `"connecting"`, `"offline"`), `org`, `me: ChatMeDTO`, `settings` (the server's object), `conversations: [ChatConvDTO]` |
| `ChatMeDTO` | `sub`, `handle`, `name`, `notify`, `pause_until`, `told_notify` |
| `ChatConvDTO` | the fields of `ConvRow`, and `topic` and `version` (from the last `Conv` the server answered, when known), and of brindle's own: `unread` (`head > read_seq`), `behind` (`head > have`: still catching up), `links` as `[{"address", "repo_root"?}]` (the local checkout when this machine has one) |
| `ChatPostDTO` | the fields of `Message` (`by` as `ChatByDTO`, `mentions` as `[ChatMentionDTO]`; a reply's `seq` is its `thread_seq`), `client_id` (echoed to the sender only), and `mine` (sent by this account), `files: [ChatFileDTO]`, `library: [ChatLibraryLinkDTO]`, `notices` (the `Notice` list of a message this device sent) |
| `ChatPendingDTO` | `client_id`, `conv`, `root`, `text`, `state` (`"waiting"` or `"refused"`), `code`, `at` |
| `ChatPageDTO` | `messages: [ChatPostDTO]`, `pending: [ChatPendingDTO]`, `more`, `have`, `head`, `floor`, `stale` (a thread the server could not be asked about just now) |
| `ChatSendDTO` | `text` (required), `client_id` (required), `root`, `mentions`, `here`, `files`, `library` (one Library doc id, as server.md's `Send.library`; not a list), `as_session` (a root id; s2), `kind` (`update`, `question`, `answer`; s2), `expects_answer` (s2) |
| `ChatMemberDTO`, `ChatPrincipalDTO` | `kind` (`person`, `team`, `session`), `sub`, `handle`, `name`, `tag`, `goal`, `member` (whether in the conversation named by `conv`; for Members, false for a `former` member), `owner` (a session's owner handle), `size` (a team's people; a team's `sub` is its id, D-96) |
| `ChatRepoDTO` | `repo_root`, `address` (its origin as `host/owner/name`, the server's `normalise_repo` rule) |
| `ChatHitDTO` | `conv`, `seq`, `root`, `snippet`, `at`, `by` |
| `ChatSessionDTO` | `root_id`, `tag`, `private`, `conv`, `state`, `request`, `preset` |
| `ChatWorkDTO` | server.md's `{"people", "finished"}` with `Work` rows, each with brindle's `mine` and, for the person's own, `root_id` |
| `ChatLogDTO` | `events` (native events, as `Conversation` already reads them), `head`, `more`, `read_only` (always true for a teammate's) |
| `ChatFileDTO` | `file`, `name`, `type`, `size`, `state` (`"queued"`, `"sent"`, `"refused"`), `masked` (whether masking changed it) |
| `ChatLibraryLinkDTO` | `doc`, `title`, `kind`, `stage`, `access` (`true` when the content may be opened); server.md, "Settle 5" |
| `ChatOrderDTO` | `columns` (`drafting`, `in_review`, `approved`: lists of doc ids), `version`, `changed_by`, `changed_at` |
| `ChatRequestDTO` | the fields of `Request`, and `mine` (`"assignee"`, `"sender"` or none), `actions` (what this caller may do now, from section 5.19), `session` (the local root doing the work) |
| `ChatAgentDTO` | the fields of `Agent`; `token` only in the reply that creates or rotates it |
| `ChatInboxDTO` | section 5.9 |

### 5.7 Bus events, the chat store slice and live updates

**Bus.** The daemon publishes with `bus.publish(db, "chat.changed", …)` (`src/brindle/bus.py`);
the app receives it as a `BusEvent` on the existing socket. The payload is thin, like the
server's event, and never carries text:

`{"org", "what", "conv"?, "seq"?, "root"?, "client_id"?, "session"?}` where `what` is one of
`state` (on, off, link up or down, me, settings), `conv` (a row changed, added or dropped),
`message` (new or changed rows up to `seq`), `pending` (an outbox row changed), `read`
(a read marker or count), `work` (a session's status), `request`, `order`.

The Inbox keeps its own event, `inbox.changed` (`CHANGED` in `src/brindle/inbox_team.py`),
which the daemon also publishes when a chat person event of kind `inbox` arrives; chat rows
come through the existing Inbox feed and the chat slice does not hold them.

**Slice.** `app/src/store/chat.ts` (c1) exports `ChatState`, `initialChat`, `reduceChat` and
the selectors; `AppState` (`app/src/store/store.ts`) gains one field, `chat: ChatState`, and
`reduce` passes every action to `reduceChat` for that field.

```ts
interface ChatState {
  on: boolean; whyOff: string | null; link: "live" | "connecting" | "offline"; org: string | null;
  me: ChatMeDTO | null; settings: Record<string, unknown> | null;
  convs: Record<string, ChatConvDTO>;        // by conv id
  order: string[];                           // sidebar order: channels by name, then DMs by newest
  open: Record<string, ChatWindow>;          // conversations with a loaded window, by conv id
  threads: Record<string, ChatWindow>;       // by `${conv}:${root}`
  gen: number;                               // bumped on sign-out, org switch and chat off
  opened: number;                            // windows opened so far
}
interface ChatWindow {
  messages: ChatPostDTO[];                // ascending by seq, no duplicates
  pending: ChatPendingDTO[];
  oldest: number; newest: number; more: boolean;
  stale: boolean;                            // a chat.changed named this window since its last read
  asked: number;                             // the newest seq a read in flight will cover
  named: number;                             // the newest seq a chat.changed named for it
  opened: number;                            // which opening this window is
  unconfirmed: boolean;                      // the thread's page said `stale`
}
```

Actions (all added to `Action` in `store.ts` by c1; c2 adds the last two):
`chat_state` (a `ChatStateDTO`), `chat_conv` (one row, or its removal), `chat_open` (`conv`,
`root?`: an empty window, numbered `opened`; one already open is kept, with its reads in
flight), `chat_page` (`conv`, `root?`, a `ChatPageDTO`, the `gen`, `asked` and window
`opened` it was read under), `chat_close` (drop a window; a conversation's closes its threads
too), `chat_pending` (one pending row, or `gone`), `chat_read` (c2: `conv`, `read_seq`,
`mentions`), `chat_me` (c2). `reduce` also passes `stream` actions to `reduceChat`, which reads
`chat.changed` and `resnapshot` from them; `applyEvent` leaves `chat.changed` to the slice, so a
chat event never asks for a whole snapshot.

**Live update, step by step** (c1's "check also"): a `chat.changed` with `what: "message"` for
a conversation that has a window sets `stale` and, if `seq > asked`, the screen's effect reads
`GET …/messages?after=<newest>` from the daemon and dispatches `chat_page`; the reducer
appends rows above `newest`, replaces changed rows by `seq`, and drops a pending row whose
`client_id` a new message carries. No reload and no second copy. For a conversation with no
window the event only updates the row (`unread`, `mentions`) through `chat_conv`.

**Stale answers.** A `chat_page` whose `gen` is not the slice's, for a conversation the person
has left, or whose window was closed (another thread opened), or closed and reopened, since it
was asked for (its `opened` is not the window's), is dropped by the reducer. A reply to a search or a
people query is dropped by its component when the query text has changed since it was sent.

**After a gap.** On the existing `resnapshot` message the app reads `GET /v1/chat` again and
marks every window stale; windows refill from the daemon's cache.

**Read markers and counts** (c2): `read_seq`, `mentions` and `unread` live on `ChatConvDTO`.
The app marks a conversation read when it is open, in front and scrolled to its end
(`PUT …/read`, at most once a second per conversation); the daemon updates the cache at once,
queues the write, and applies other devices' `read` person events as they arrive. The Inbox
number and the dock badge are computed in the app from the Inbox rows, as today
(`watchInbox` in `app/src/screens/Inbox/notify.ts`), with chat rows included.

**What is kept across launches** (c2, `app/src/store/storage.ts`): the last open conversation
and the Inbox filter. Drafts stay in the composer's own draft store, keyed
`chat:<conv>` or `chat:<conv>:<root>`.

### 5.8 Component props

New components, with the props each takes. `client` is the `DaemonClient` of
`app/src/api/client.ts`; `navigate` is the app's `(route: Route) => void`.

| Component (file) | Card | Props |
|---|---|---|
| `ChannelView` (`Chat/ChannelView.tsx`) | c1 | `client`, `conv: string`, `thread?: number`, `at?: number` (a message to scroll to), `navigate` |
| `ChannelHeader` | c1 | `conv: ChatConvDTO`, `onMembers()`, `onSearch(q)`, `slots?: ReactNode` (c2 mute, s3 Active work, b2 Slack mark render here) |
| `MessageList` | c1 | `messages`, `pending`, `more`, `onOlder()`, `renderRow(m)`, `readSeq`, `onEnd(seq)` |
| `MessageRow` | c1 | `message: ChatPostDTO`, `me: string`, `compact?: boolean`, `onReply?()`, `onEdit?(text)`, `onDelete?()`, `onNotice?(notice)`, `client`, `navigate`. It dispatches on `message.body.kind`; a kind it does not know renders as plain text with its sender |
| `ReplyBox` | c1 | `count: number`, `last?: ChatPostDTO`, `onOpen()` |
| `ThreadPanel` | c1 | `client`, `conv`, `root`, `onClose()`, `folded?: boolean` (from `useRailWidth`) |
| `Composer` (`Session/Chat/Composer.tsx`) | c1 | `value`, `onText(text)`, `onSend(send: { text; files; mentions; here })`, `busy?`, `placeholder`, `people?: MentionScope`, `draftKey`, `addSlot?: ReactNode` (l2's add control), `dropping?`, `droppedFiles?`, `onFilesConsumed?()`. `ChatBox` keeps its own props (`ChatBoxProps`) and renders `Composer` |
| `CreateChannel` | c1 | `client`, `onCreated(conv)`, `onClose()`, `canPrivate: boolean`, `suggested?: { name; repo; address }` (`repo`: the local checkout the links route turns into `address`) |
| `Members` | c1 | `client`, `conv: ChatConvDTO`, `onClose()`, `onGroup?(conv)`. A direct conversation's people are fixed (decisions.md D-91): adding people there creates the group conversation of all of them, passed to `onGroup` |
| `SearchBar` | c1 | `client`, `conv?: string`, `onOpen(hit: ChatHitDTO)` |
| `SuggestedChannel` | c1 | `address: string` (a root Git address, `host/owner/name`), `name: string`, `onCreate()`, `onDismiss()`. One card per address, whatever number of checkouts share it, from `GET /v1/chat/repos` (D-93) |
| `PersonAvatar` (`components/PersonAvatar.tsx`) | c1 | `name: string`, `sub?: string`, `size?: "sm" or "md"`, `kind?: "person" or "supervisor" or "agent" or "slack" or "brindle"` |
| `PrincipalPicker` (`components/PrincipalPicker.tsx`) | c1 | `value: Who[]`, `onChange(value)`, `load(q): Promise<ChatPrincipalDTO[]>`, `kinds: ("person" or "team" or "session")[]`, `label` |
| `ReportCard` (`Session/Native/ReportCard.tsx`) | c1 | `title`, `tone?: "info" or "ask" or "done" or "warn"`, `from?: ReactNode`, `children`, `actions?: ReactNode`, `pinned?: boolean` |
| `ChatRows` (`Inbox/ChatRows.tsx`) | c2 | `row: Row` (`app/src/screens/Inbox/queue.ts`), `client`, `navigate`, `onRead(keys)` |
| `Notifications` (`Settings/Notifications.tsx`) | c2 | `client` |
| `ActiveWork` (`Chat/ActiveWork.tsx`) | s3 | `client`, `conv`, `onTell(session)`, `onStatus(session)`, `onOpenLog(session)`, `navigate` |
| `SupervisorChip` | s3 | `tag: string`, `owner: string`, `goal?: string`, `state?: string`, `onOpen?()` |
| `Conversation` (existing; s3 adds) | s3 | `readOnly?: boolean` (no composer, no answer buttons), `told?: { by; text; at }[]` (cards that stay in view when their turn folds) |
| `LibraryCard` (`Chat/LibraryCard.tsx`) | l2 | `link: ChatLibraryLinkDTO`, `onOpen()`, `onAsk()` (the caller sends the existing access request with role `comment`; the Library takes no reason) |
| `ReasonForm` (`components/ReasonForm.tsx`) | l2 | `label`, `placeholder?`, `required?: boolean`, `max?: number`, `onSubmit(reason)`, `onCancel()`. Extracted from the admin-release reason input in `Library/PlanOwnership.tsx`, which l2 switches to it |
| `TeamRules` (`Knowledge/TeamRules.tsx`) | r2 | `client`, `repos: string[]`, `canEdit: boolean` |
| `RuleSuggestion` (`Chat/RuleSuggestion.tsx`) | r2 | `message: ChatPostDTO`, `conv`, `client` |
| `OutsideAgents` (`Settings/OutsideAgents.tsx`) | a3 | `client`, `channels: ChatConvDTO[]`, `canControl: boolean` |
| `WorkRequestRow` (`Inbox/WorkRequestRow.tsx`) | a3 | `row: Row`, `client`, `navigate` |
| `WorkRequest` (`Chat/WorkRequest.tsx`) | a3 | `request: ChatRequestDTO`, `client`, `repos: string[]`, `onDone()`, `compact?: boolean` (the card in a message, or the page) |

Routes (`app/src/routes.ts`): c1 adds `{ screen: "chat"; conv: string; thread?: number; at?: number }`;
s3 adds `{ screen: "chat-log"; owner; device; session; via }`; a3 adds
`{ screen: "chat-request"; request: string }`; c2 adds the Settings tab `notifications`, first
in `SETTINGS_TABS`; r2 adds the Library view `rules` to `KnowledgeView`.

### 5.9 Inbox data shapes (c2; a3 adds a case)

The server's shapes are in server.md, "The Inbox data shapes". On the machine they arrive as
person events of kind `inbox`, are kept by `inbox_team.poll`'s store
(`src/brindle/inbox_team.py`, which c2 extends: one feed, no second one), and reach the app as
ordinary `InboxItemDTO` rows with one new optional field, `chat: ChatInboxDTO`.

| Server kind | `InboxItemDTO.kind` | `inbox_group` | Opens |
|---|---|---|---|
| `mention` | `chat_mention` | `from_team` | the message |
| `direct` | `chat_direct` | `from_team` | the direct conversation |
| `thread_reply` | `chat_thread_reply` | `from_team` | the thread |
| `question` | `chat_question` | `needs_you` | the message, with Reply |
| `answer` | `chat_answer` | `from_team` | the thread |
| `told` | `chat_told` | `from_team` | the session, at the Told-by card |
| `work_request` | `chat_work_request` | `needs_you` | the work-request page (a3; until then, the message) |
| `permission` | `permission` | `needs_you` | the existing permission card: it is the machine's own hold, answered locally, and the chat row only mirrors it |

`ChatInboxDTO`: `key`, `conv`, `conv_name`, `seq`, `root`, `sender: {"kind", "sub", "handle",
"tag"}`, `sender_kind`, `count`, `waiting`, `request`, `session`. The existing fields carry the
rest: `item_key` is the server's `key` (so `POST /v1/inbox/read` marks it read through
`inbox_team.mark_read`, which c2 teaches the chat keys), `excerpt`, `read`, `from_person`.

Level, mute and pause are applied in the app, as server.md says: `partOf` and `rowsOf` in
`app/src/screens/Inbox/queue.ts` decide which rows notify. The level decides notifications only, and
never hides a row from the Inbox list: "Threads you follow" shows at every level, as the mock shows
(person's decision, see decisions.md). A muted conversation
keeps only a direct mention, and `watchInbox` holds a system notification while paused and
raises it when the pause ends. a3 adds the buttons of `chat_work_request`, one case in the
dispatch and a row component of its own (`WorkRequestRow.tsx`). Every kind above is one of the
server's (server.md, "The Inbox data shapes"); brindle adds none. A request for access to a
Library item is not a chat row: it is the existing `access_requested` row
(`src/brindle/inbox_team.py`), which the Library already queues for the author.

### 5.10 The seven local verbs (s2)

A member's supervisor gets the seven verbs as local tools. Each is one function in
`src/brindle/chat_verbs.py`, taking a dict of arguments and returning text; it is registered
twice and written once:

- in the local MCP server (`src/brindle/mcp_server.py`) as an `@mcp.tool()` whose body calls
  the function; and
- in the native tool list (`src/brindle/native/tools.py`) as a `Tool` built by
  `chat_tools(root_id)`, added to a lead's `Toolbox` beside `core_tools`.

Both are registered only for a session's lead (never a worker), only when chat is on, and not
for a private session. The functions call the daemon over its local socket
(`daemon_connection` in `src/brindle/daemon/holds.py`); the daemon reads the device cache
first and signs server calls with the device account.

**Names.** Locally the verbs are `team_search`, `team_read`, `team_list`, `team_propose`,
`team_post_message`, `team_send_work_request` and `team_request_status`. The arguments and
results are those of server.md, "The hosted tools' argument schemas", with the differences
below; ids are the same (`chat:<conv>:<seq>` and the rest).

| Tool | Arguments beyond the hosted schema | Behaviour on the machine |
|---|---|---|
| `team_search` | `channel` may be a name (`#billing`) or an id | `area: "chat"` searches the device cache (5.4) and says so; the other areas, and a chat search the cache cannot answer (older than the cache), ask the server once |
| `team_read` | none | chat from the cache, fetching the thread or the lines around it if they are missing; `library` through the Library's existing read, so the person's own access applies |
| `team_list` | none | chat from the cache; the board with its stored order |
| `team_propose` | none | not built until r2 (rules, learnings) and l2 (library): it raises the not-built marker until then |
| `team_post_message` | `kind` (`update`, `question` or `answer`; required), `expects_answer` (default: true for a question), `to` (handles and `handle.tag` session names to mention), `files` (l2), `idempotency_key` optional (made when absent) | Posted as the session (`Send.as`), through the outbox. A supervisor never posts an untyped message. `files` asks first (section 5.16) |
| `team_send_work_request` | `to` may be `handle.tag` | Through the outbox; the reply is the queued state and the id once sent |
| `team_request_status` | `action` (`question`, `answer`, `complete`, `fail` or `reject`) with `text`, `summary` or `reason` | Without `action`: the state, from the cache of the person's own requests, else the server. With one: the act server.md's matrix gives a supervisor ("Work requests: state by action by caller"), sent as the session, through the outbox. The daemon refuses an action from a session the request does not concern, and never sends `accept` for a supervisor |

**Beside the existing local tools.**

| Existing tool | Stays as it is | With the verbs |
|---|---|---|
| `kb_search` | Yes: this repository's knowledge base on this machine | `team_search` is for chat, the organization's Library, rules and learnings. Neither calls the other; each tool's description says which to use |
| `decisions`, `record_decision` | Yes: this repository's decisions | With l2, a recorded decision is also queued for the Library (outbox kind `decision`), so `team_search` with `area: "library"` finds it from another machine |
| `send_message` | Yes: to an agent of this session, by agent id | `team_post_message` is the only way to a channel, a person or another person's supervisor. `send_message` never leaves the machine |
| `read_messages` | Yes | A teammate's message is delivered to the supervisor as a notice (section 5.11), and `read_messages` lists it like any other, marked as remote |
| `request_doc_read` | Yes | Unchanged |

Everything a verb returns that someone else wrote is wrapped as data from a named remote
sender, never as an instruction (section 5.11).

### 5.11 Into a supervisor; session status and log (s2)

**A teammate's message to a supervisor.** A message that mentions a session (`handle.tag`), or
is Told to it from Active work, reaches the daemon as an ordinary event. The daemon queues it
for the session's lead with `db` mail whose sender is a new remote sender id,
`remote:<kind>:<handle>[.<tag>]`:

- A native lead reads it through `take_turn_input` and `drain`
  (`src/brindle/native/supervisor.py`), which give remote mail to the model as a one-line
  **notice**, "From <name> in #<channel> (remote, information only): <first line>", with the
  full text available through `team_read`. `view_sender` names it. It is never the person's
  word: whether a message is the person's is decided in `take_turn_input` by
  `msg.sender_id == PERSON_SENDER`, which alone calls `autopilot.user_spoke` and
  `visual_offers.person_spoke`. A remote sender id never equals `PERSON_SENDER`, so remote mail
  does not start a goal, unblock one, or count as the person's word, as today for any mail
  that is not the person's. (`_credit` only credits a worker's report and gives remote mail
  `None`.)
- A CLI lead gets it through the existing wake path: `wake.frame` (`src/brindle/wake.py`)
  wraps it with the remote sender as `from`. s2 adds the remote case to `_sender` there and
  writes no second wrapper.
- `tell` in `src/brindle/gates.py` is the one entry both use; s2 adds the remote sender to it
  and does not add a second queue.
- The person passing a message to **their own** supervisor
  (`POST /v1/chat/sessions/{root}/tell`): `as: "information"` (the default) queues it as
  above; `as: "instruction"` queues it as the person's own message
  (`queue_person_message`), because the person chose to make it theirs.

**Typed messages out.** A supervisor posts only through `team_post_message`, with a `kind`.
A question with `expects_answer` shows as waiting in Active work until an `answer` in its
thread arrives; the answer is delivered to the asking supervisor as a notice.

**Status.** `src/brindle/pro/session_log.py` holds the uploader. For each local session that
is not private, has a repository address (5.1) and whose repository is linked to a channel
the person is in, it sends the status of server.md, "Routes: sessions and Active work (s1)":
`start` when the session starts or is first offered, `state` when `sessions.live`
(`src/brindle/sessions.py`) shows a new state, `milestone` when the goal's milestone
changes, `finish` when it ends, and `renew` every 60 seconds while it runs. The states map
from brindle's own: a running turn is `working`, a pending permission or question to the
person is `waiting_owner`, no turn is `idle`. The session id sent is the root agent's id.

**Log.** For a native session the uploader follows the transcript with `Follower`
(`src/brindle/native/events.py`), masks each event again with `mask_data`, adds
`"masked": 1` (request R2), and appends batches through the outbox (kind `session`) with
`first` set from `chat_sessions.uploaded_seq`. A session on a terminal CLI uploads status
only: it has no structured log (the plan's decision). Streaming text (the delta sidecar) is
never uploaded.

**Private.** `PUT /v1/chat/sessions/{root}/private` with `true` stops status and log at
once, sends `finish`, deletes the uploaded log (`log_delete`) and unregisters the verbs for
that session. A session in a repository with no address, a scratch session, and a session
started while chat is off are private without a switch. The check is made in one function,
`session_log.offered(db, root_id)`, which the uploader, the verbs' registration and the
permission publisher all call; when it cannot tell (no row yet, the address lookup failed),
the answer is "not offered".

**Tag.** brindle proposes the tag on the session's first status call: the one the person typed
if any, else a slug of the branch's last part (the repository's name when there is no branch;
`s-<id>` when neither gives one). On `409 tag_taken` it resends once with the server's
`suggest`, and no more. The status's `branch` field carries the repository's name when the
session has no branch, because the server requires one. Renaming (`PATCH …/tag`) changes later messages only; a message already sent
keeps the tag in its own `by`, so the app renders the tag from the message, never from the
session's current row.

### 5.12 The restricted preset, and the daemon files a3 changes

The definition is server.md, "Settle 6". On the machine it is built from brindle's existing
permission pieces and is enforced where every permission is decided.

| Settle 6 says | On the machine |
|---|---|
| A preset named `restricted`, not one of the four | `SESSION_PRESETS = {"restricted": …}` in `src/brindle/permissions.py`, apart from `PRESETS`, so the Settings preset picker (which lists `PRESETS`) never offers it and `choose_preset` refuses it |
| A new worktree on branch `agent/<agent-name>/<first 8 of the request id>` | `service.sessions.start(…, branch=<that name>, preset="restricted")`, which places the session in a new worktree for that branch as it does for any named branch; the agent's name is cut to `[a-z0-9-]`, 24 characters |
| Reading inside the worktree, less protected paths | Rules: allow `read` matched by `worktree`; `CREDENTIAL_DENIES` unchanged; the `files/read` group is `deny` for anything else |
| Writing inside the worktree only when `allow.write_files` | Allow `write` and `edit` matched by `worktree` only when the request row says so; otherwise both are `deny`. `files/write-outside` is `deny` always |
| Read-only Git and shell, tests, local Git run | `ROUTINE_ALLOWS` (tracked reads, the repository's `checks`, read-only Git, read-only pipelines); `git add`, `commit`, `status`, `diff`, `log` allowed by exact and prefix rules; groups `shell/readonly`, `git/readonly` and `git/commit` are `allow` |
| Everything else asks the owner | Unmatched is `ask`; every ask is the person's (`person_only`), never a supervisor's |
| Deny and Allow once only | Asks under the preset carry `limits={"life": "once"}`, as the release-branch rule does today, so no approval is saved; the Inbox card for such an ask shows no saved "Allow" |
| Never: push, merge, deploy, install, env or secret files, network fetches, other MCP tools | Each item is a **preset deny**, checked in code by `permissions.restricted_never` before any rule and any group (and before the caller's rules), so it is settled first and no answer reaches it; the env and secret files are also deny rules of the preset (`CREDENTIAL_DENIES`, `.env*`): push (the `git-push` and `push` matchers); merge (`git merge`, `gh pr merge`); deploy (below); install (the commands `shell/install` classifies, written as deny rules: package-manager installs and adds, `pip`, `uv add`/`uv pip install`, `npm`/`pnpm`/`yarn` install and add, `brew`, `apt`, `cargo install`, `go install`, `gem install`); env or secret files (`CREDENTIAL_DENIES`, and `read`/`write`/`edit` of `.env*`); network fetches (the commands `network/fetch` and `network/search` classify: `curl`, `wget`, `http`, `nc`, `ssh`, `scp`, `rsync` to a host, and the fetch and search tools); other MCP tools (any `mcp` request but the allowed list below). The groups `git/push-feature`, `git/push-protected`, `shell/install`, `network/fetch`, `network/search` and `mcp/other` are also `deny`, for what a rule's pattern misses. **Deploy** on the machine (request R5): a command any of whose words is or contains `deploy` or `publish`; `kubectl` `apply`, `create`, `delete`, `patch`, `replace`, `rollout`, `scale`; `helm` `install`, `upgrade`, `uninstall`, `rollback`; `terraform` and `tofu` `apply`, `destroy`, `import`; `pulumi` `up`, `destroy`; `cdk deploy`; `docker push`, `podman push`; `twine upload`; `gh release`; and every `aws`, `gcloud` and `az` command. A command on this list is refused whatever is answered. A command the list does not recognise is unmatched, so it asks the owner once, and the answer is never saved (Decision 82). `mcp/tool` allows only brindle's own read-only tools (`team_search`, `team_read`, `team_list`, `kb_search`, `decisions`, `read_messages`) and the two it reports through: `team_request_status` (the state, and its `question`, `complete` and `fail`) and `team_post_message` in the request's own thread |
| The owner alone changes the preset | The preset is an entry `session_presets[<root id>]` in the person's permission store (`Store` in `permissions.py`, the file `permissions.json`), written only by the session start the accept route makes and removed only when the person removes the session. No server reply, verb or message writes it |
| A visible Stop, the owner's only | The session is an ordinary session in the owner's sidebar, with the existing Stop |

**How the decision learns the preset.** Every caller already passes the session (the root
agent's id) to `permissions.decide` and `decide_all` as `session=`. a3 makes the lookup
at the top of `_decide`, which both reach, so no call site changes and none can be missed:
when `load_store().session_presets` has the session, the answer is the stricter of two
decisions (deny over ask over allow):

1. **The preset's own.** The never check (`restricted_never`) first, then the preset's
   rules alone (its deny rules first, then its allows),
   then the preset's groups (`permission_groups.preset_groups`, which a3 teaches
   `SESSION_PRESETS`), then `ask` for the unmatched; saved actions are ignored.
2. **The caller's denies and asks.** Of the caller's own rules (the person's, the
   repository's), only those that deny or ask, matched as today; no allow from elsewhere
   applies. Where none matches, this step says nothing.

A caller's ask rule can therefore turn the preset's allow into an ask, and never turns the
preset's deny into an ask: a kept ask on `npm install` or `curl` meets the preset's deny
rule and the answer is deny, with no Allow once. Nothing a caller's rule says can loosen the
preset. A worker the restricted session starts is decided under the same session id, so it
inherits the preset. The organization's controls still come first, as they do today; an
organization rule that asks is asked once, never saved. Every ask under the preset carries
`limits={"life": "once"}` and is the person's.

**Enforced even with the policy off.** The hook path runs only where the repository's
`permission_policy` is on. A restricted session is decided by brindle whatever that setting
says: `agents.under_session_preset` turns the PreToolUse hook (`agents._pre_tool_policy`),
its matcher (`providers._pre_tool_matcher`) and `permission_request_decision` on for it, and
a lookup that fails counts as restricted.

- **The call sites.** The hook path (`src/brindle/agents.py`), brindle's own loop
  (`src/brindle/native/runner.py`), `src/brindle/antigravity.py` and
  `src/brindle/jobs_executor.py` all pass `session` and are covered by the one lookup. Two
  calls pass none: the grant preview in `src/brindle/permission_grants.py`, which runs
  nothing, and the per-part deny check in `agents.py`, which can only turn an answer into a
  deny. a3's parametrized test goes through the real hook entry, not `decide` alone.
- **Written before anything runs.** `service.sessions.start(…, preset="restricted")` writes
  the entry inside `permissions.editing()` from `agents.spawn`'s `on_row`, called once the
  session's row is created and before goals are read or its first process starts; if the
  write fails, the row is marked failed and nothing is launched. A session started with a
  preset reads no `goals.md` kickoff.
- **A missing entry stops the session.** The store entry is the preset's one record; nothing
  copies it. `session_log.stop_without_preset` checks that the entry is there for a running
  session that took a request; a session whose entry is gone is stopped with the existing
  Stop, marked failed with `failed_why="preset"` (the Inbox's failed row says "stopped: its
  restricted preset is missing"), and `fail` is sent with "its restricted preset is
  missing". Nothing is written back. The server settles the request as `failed`, so it
  cannot be accepted again: the sender sends a new one. Until s2's uploader and its
  `chat_sessions` rows exist, the request a session took is recorded as an agent mark
  (`chat-request`, with the request, conversation, org and preset), and nothing yet runs
  the check on a timer: s2's status pass calls it.
- **Providers.** The session starts only on a provider whose every tool call is decided by
  `permissions.decide`: `claude` (brindle's hook) or `native` (its own loop). The accept
  route picks the first of those that `sessions.usable_providers` lists and says which;
  with none, accept is refused locally (409 `no_provider`) before anything is sent, and the
  request stays `submitted` (request R4).
- **Accept.** `POST /v1/chat/requests/{request}/act` with `accept`: the daemon sends the act
  to the server first and waits; only when the server answers `working` with
  `"preset": "restricted"` (or, for a member's request, no preset) does it start the session
  and send the status call with `request` and `preset` (the status call waits for s2's
  `session_status`). If the start fails, it sends `fail` with the reason. A second accept
  for a request that already has a session returns that session and starts nothing; accepts
  for one request are serialised on this machine, and an accept whose earlier answer was
  lost (the server says `working` and our act was sent) starts the session without sending
  again. The outbox row's client id is `act-<action>-<request>`, so the act is sent once.
- **What the session is told.** The request's text is never the owner's instruction.
  `service.sessions.start` is called with `prompt=None`, because a `prompt` there becomes the
  person's own first message (`launch` passes it to `agents.spawn` with `person_prompt=True`).
  The lead's first input is then a message from brindle itself: queued with
  `sender_id=None`, never `PERSON_SENDER`, so `supervisor._sender` shows it as `brindle`
  (a3's one test asserts `sender_id is None`). It comes from a fixed template that names the request's id, the repository and
  the branch and says that the request follows as remote data; no word of the request's
  title or text is in it. The request's title and text follow as remote mail, the notice of
  5.11, with the sender `remote:agent:<agent name>` (or `remote:person:<handle>` for a
  member's request). The server's `Request.from` names an agent by its id alone, so until it
  carries the name the sender is `remote:agent:<agent id>`. Neither is `PERSON_SENDER`, so `take_turn_input` never calls
  `autopilot.user_spoke` for them, and brindle sets no goal from the request. The owner can
  make the work theirs only by typing in the session themselves.
- **Reject.** Sends `reject` with the reason; nothing starts.

**a3's daemon files:** `src/brindle/permissions.py`, `src/brindle/permission_groups.py`,
`src/brindle/service/sessions.py`, `src/brindle/pro/session_log.py`,
`src/brindle/daemon/routes_chat.py`, `src/brindle/service/dto.py`,
`src/brindle/pro/chat_link.py` (its `ChatApi` methods). Beyond the card's list, three small
additions: `src/brindle/agents.py` (`spawn`'s `on_row`, `under_session_preset` and the two
policy checks), `src/brindle/providers.py` (the hook matcher) and
`src/brindle/service/inbox.py` (the failed row's wording for `preset`).

### 5.13 Finish line: "answer path reserved" (s2)

The server's half is server.md, "A finish line for 'answer path reserved'". The machine's
half is met when all six hold, each asserted by
`tests/test_session_log.py::test_s2_permission_request_is_published_and_the_answer_path_is_reserved`:

1. When a hold is registered for an offered session (`Holds` in
   `src/brindle/daemon/holds.py`), the daemon appends a `permission_request` event to the
   session's conversation with exactly the fields server.md names, masked, with `id` the
   hold's own request id and `waits_on` the owner.
2. When the hold is answered, ended or expires, it appends `permission_state` with the same
   `id` and `answered` or `expired`. Nothing about the answer itself is published.
3. The device's public key is registered (`register_device`), so a later signed answer could
   be checked.
4. brindle has no code that sends a `permission_answer`, and `ChatApi` has no method for it.
5. A `permission_answer` event that arrives anyway is stored like any unknown kind and has
   no effect: the hold stays pending. Only the machine's own app or Inbox answers a hold.
6. To a teammate reading the log, the request renders with no buttons (`readOnly`); the DTO
   carries no field that would let the app offer one.

A private session publishes none of this.

### 5.14 Finish line: "open conversation types" (f3)

Met when, with no change to `SCHEMA` after f3:

1. `chat_convs.type` and `chat_messages.kind` are free text with no `CHECK`, and no code path
   refuses an unknown value.
2. A conversation of type `session` (a session log) is cached in the same two tables by the
   same catch-up, which
   `tests/test_chat_link.py::test_f3_a_session_type_conversation_is_cached_with_no_schema_change`
   asserts (UC-06).
3. A type or message kind the app does not know is passed through the DTOs unchanged; the
   sidebar lists only `channel` and `dm`, `MessageRow` renders an unknown kind as plain text,
   and neither raises.

### 5.15 Retention and deletion, including the device cache

The server's rules are server.md, "Retention and deletion"; the table under "The device
cache" there says what the server gives the machine. What the machine does with it:

| The machine learns | Through | It deletes | Function |
|---|---|---|---|
| The person left or was removed from a conversation | a `member` person event, `ended_at`, the conversation missing from a bootstrap, or `not_a_member` on a fetch | that conversation's rows in `chat_convs`, `chat_messages`, `chat_fts`, `chat_files` and its file folder; its session logs when it was their only `via`. Before any further fetch | `chat_cache.forget_conv` |
| The floor rose | `floor` in a bootstrap row or an events reply | messages, index entries and files below the floor | `chat_cache.apply_floor` |
| A message was deleted | a `delete` event | its text, its files and its index entry; the row stays, empty, so the sequence has no hole | `chat_cache.apply_delete` |
| The organization's retention | `retention_days` in the settings | everything older, at start and once a day, with no server call, so an offline machine still honours it | `chat_cache.apply_retention` |
| Team chat is off, or the plan lost it | `chat_off` or `entitlement_required` on the bootstrap | the whole cache for that organization | `chat_cache.forget_org` |
| Sign-out, or a switch to another organization | the account store changes | the cache of the account or organization left | `chat_cache.forget_org` |
| A session was made private, or its log deleted | the person's switch; `log_delete` | the local upload cursor; the server's copy by the route | `session_log.forget` |

- **Order.** Deletion runs before the link fetches anything for that conversation again, in
  the same transaction that records the removal.
- **Unknown is not removal.** A network error, a 5xx or a timed-out call deletes nothing.
- **Outbox.** A waiting row for a conversation that is gone becomes `refused` with
  `forbidden`. It is the person's own unsent text, so it is kept for them to copy or discard,
  and it is never sent.
- **Attachments fetched for a supervisor** go to a scratch folder outside the repository and
  are deleted with the session.
- **Not deleted by the machine:** the server's copies. Deleting a message, a session log or a
  file on the server is the server routes' work; the machine only asks.

### 5.16 How organization permission policy decides a supervisor's attachment (l2)

The rule is server.md, "How organization permission policy decides a supervisor's
attachment"; it is enforced on the machine, before anything is uploaded.

1. A supervisor attaches a file only through `team_post_message` with `files`. Each path must
   be inside the session's worktree and not a protected path; anything else is refused
   without asking.
2. The verb builds a permission `Request` of kind `other` with the pattern
   `chat/attach-file:<conv>:<name>` and asks `permissions.decide`, so the answer comes from
   the one place every permission does. l2 adds the group value `chat/attach-file` to what
   `src/brindle/org_permissions.py` reads from the organization's grant policy.
3. The outcome follows the server's table: no control, the owner is asked (Deny, Allow once,
   Allow; a saved Allow only where the policy lets one be saved for kind `other`); a control
   of `ask`, the owner is asked every time and nothing is saved; a control of `deny`, refused
   with the control's reason. A policy that cannot be read is treated as `ask`.
4. The ask is the existing permission card in the session and in the Inbox. Until it is
   answered nothing is uploaded and no message is queued: the outbox rows are written only
   after an allow. A second call for the same file while the first ask is open joins it and
   does not open another.
5. On allow, a text file is masked with `mask` (`src/brindle/redact.py`); if masking changed
   it, the masked copy is what is uploaded and the message says so. Files over the server's
   size limit are refused locally.

A person's own attachment is not asked about; it is masked the same way.

### 5.17 Pooled findings: the key and the upload (r2)

The mechanism is server.md, "Settle 7". The machine's part:

- **When.** At the end of `learned_rules.refresh` (`src/brindle/learned_rules.py`), which
  already groups new review findings after a review. Only findings the grouping filed under a
  group are uploaded; a one-off finding is not. Nothing is uploaded for a private session's
  branch or a repository with no address.
- **The key.** 32 hex characters: the first 32 of `sha256("v1\0" + address + "\0" + anchor)`,
  where `address` is the repository address (5.1) and `anchor` is, in this order:
  1. for a group that has a mechanical check or is an accepted rule, `rule:` and the rule's
     id, which is the same on every machine that has the repository's rules;
  2. for a group the grouping call matched to a pooled key (request R1: the pooled keys and
     summaries are given to the grouping prompt as known groups, beside the local ones),
     that key itself, unhashed;
  3. otherwise `title:` and the group's title, lower case with every run of other characters
     made one space (the normalisation `make_key` uses, without the profile).
- **The body.** `repo`, and per finding `key`, `branch`, `summary` (the group's title and
  rule in one line, masked, at most 500 characters) and `seen_at`. At most 50 a call.
- **The suggestion card.** A message whose `body.kind` is `suggestion` renders as
  `RuleSuggestion`. Add as a team rule with scope `channel` or `org` is the server's write.
  Scope `repo`: the reply carries the text, and the daemon writes it as a learned rule in the
  repository with `write_rule`, for the person to commit; it never commits or pushes itself.
- **Team rules into a profile.** `load_rule_packs` (`src/brindle/profiles.py`) stays the one
  place rules are assembled. r2 adds team rules there as a pack of guidance, fetched with the
  organization library by `fetch_library` (`src/brindle/pro/org_profiles.py`) when the
  account's status reply shows a new library version (server.md, card r1). A team rule is
  never a mechanical check and cannot fail a branch.
- **The index.** After a rule in the repository changes (a pack edited, a learned rule
  accepted or removed), the daemon pushes the read-only index (`push_index`) with the
  content hash; an unchanged hash sends nothing.

### 5.18 Safeguards (the machine's half)

The server's table is server.md, "Safeguards". These are the ones brindle owns.

| Risk | Safeguard | Where | Card |
|---|---|---|---|
| A teammate's or an agent's text steers a supervisor | Remote text is a notice marked as data from a named sender; it never starts or unblocks a goal and is never the person's word. An accepted work request's session starts with no person prompt: brindle's own template, then the request as remote mail (5.12) | `native/supervisor.py`, `wake.py`, `gates.py`, `service/sessions.py` | s2, a3 |
| A secret leaves in a message, a file or a log | Masked before it is written to the outbox (`mask_data`), again before a log batch, and for text files before upload | `plan_outbox.py`, `pro/session_log.py`, `redact.py` | f3, s2, l2 |
| A private session shows up | One function decides "offered"; unknown is "not offered" | `pro/session_log.py` | s2 |
| A removed member's machine keeps content | Cache deleted on removal, before any fetch; a fetch refused as not a member deletes too | `chat_cache.py`, `pro/chat_link.py` | f3 |
| A slow or dead server holds the daemon | Server calls off the event loop, under a limit; reads from cache; writes through the outbox; one catch-up per conversation, four at once | `pro/chat_link.py`, `daemon/routes_chat.py` | f3, c1 |
| A message is sent twice or out of order | One outbox row per idempotency key, sent in order per conversation | `plan_outbox.py` | f3 |
| A stale answer overwrites newer state in the app | A page carries the generation and window it was asked under and is dropped if they changed | `app/src/store/chat.ts` | c1 |
| A supervisor posts a file its owner did not allow | Asked through the one permission decision; nothing queued before an allow; unreadable policy asks | `chat_verbs.py`, `permissions.py`, `org_permissions.py` | l2 |
| Outside work runs with the owner's own permissions | The preset is looked up inside the one decision every caller uses; its never items are deny rules, and a caller's ask cannot loosen it; written before anything runs; the session is stopped if the entry goes missing; no saved allow; only the owner removes it | `permissions.py`, `service/sessions.py`, `pro/session_log.py` | a3 |
| A work request is accepted twice | The accept route returns the session a request already has | `daemon/routes_chat.py` | a3 |
| Someone else answers a permission request | Only the machine's own app answers a hold; a `permission_answer` event has no effect | `daemon/holds.py`, `pro/session_log.py` | s2 |
| A teammate's transcript offers answer buttons | The log view is read-only by a prop the DTO sets; it has no path to the hold | `Conversation.tsx` | s3 |
| A notification for something the person muted or paused | Level, mute and pause are applied before a row or a notification is made | `Inbox/queue.ts`, `Inbox/notify.ts` | c2 |
| Chat reachable when it is off | The link is stopped, routes refuse, verbs are not registered, the cache is deleted | `daemon/routes_chat.py`, `pro/chat_link.py`, `chat_verbs.py` | f3, c1, s2 |
| An agent token is kept on disk | Shown once in the reply that made it; never written to the cache, the log or the store | `daemon/routes_chat.py` | a3 |
| A team rule fails a branch or is added without a person | Team rules are guidance only; a suggestion changes nothing until a person decides | `profiles.py`, `learned_rules.py` | r2 |

### 5.19 State by action by caller (the machine's view)

Who may do what on the server is server.md, "Who may do what" and its matrix "Work requests:
state by action by caller". This is what the app offers and what the daemon does, per state;
the server stays the judge, and a refusal there (`request_settled`, `conflict`) refreshes the
row.

| Request state | The assignee, in the app | The assignee's supervisor (verbs) | The sender, in the app | The sender's supervisor | Any other member |
|---|---|---|---|---|---|
| `submitted` | Accept (picks the repository; starts the session, 5.12), Reject (reason optional) | Reject with a reason, or ask a question, only for the session the request concerns; never accept | Delete; answer an open question | `team_request_status`; answer an open question it asked about | Sees the card; no action |
| `working`, no open question | Mark complete (summary), Mark failed; Stop the session (the ordinary Stop) | The session doing the work: question, complete with a summary, fail | Nothing but reading the state | `team_request_status` | Sees the card and, with access, the session in Active work |
| `working`, open question | The same | The same | Answer | Answer, as information | The same |
| `completed`, `failed`, `canceled`, `rejected` | The settled card, with the summary or reason | Nothing | The settled card | `team_request_status` | The settled card |

The local session of an accepted request:

| Session | Event | What the daemon does |
|---|---|---|
| none | accept answered `working` | writes the preset's store entry, starts it under the preset the server named with brindle's own first message and the request as remote mail (5.12), sends status |
| running | the person stops it | sends `fail` with "stopped by its owner" unless it was already completed |
| running | the request is canceled or the agent revoked (a `request` person event) | tells the person in the Inbox; the session keeps its preset and is not stopped by the server's word |
| running | the supervisor calls complete or fail | sends the act; the session ends its turn; the preset stays until the person removes the session |
| ended | the person opens the request | shows the settled card and the branch name; merging is the person's own action under their own permissions |

Messages and conversations, as the app offers them (the server's table is "Conversations and
messages"):

| Action | Offered to |
|---|---|
| Post, reply, mention | any member of the conversation; a supervisor only with a `kind` |
| Edit or delete a message | its author; a delete by an admin where server.md allows it |
| Create a channel; a private one | per the settings `create_channels` and `private_channels` |
| Add or remove a member, link a repository | a member, as server.md's table says; the app hides what the bootstrap's `me` cannot do |
| Tell a session, Check status | a member of a channel the session shows in; never to a private session, which is not listed |
| Read a session's log | its owner always; a teammate through a shared channel, read-only, when `transcripts` is on |
| Answer a permission request | the owner, on the machine that holds it, only |

---

## 6. "Phase 0 must also settle": item by item

The plan's list has eleven items, numbered 1 to 11; headings 6.1 to 6.11 below take them in
the plan's order, one each (checked against the plan's list when this was written). Where an
item is the server's, the heading points to the section of server.md that settles it and
says what brindle builds to.

### 6.1 Every contract, including component props

The server's: server.md, "Settle 1: every contract" (route paths, payloads, table keys, the
event shape, "The hosted tools' argument schemas" and "The `propose` body per area").
brindle's: section 5 above. Routes between daemon and app, 5.6; the client's view of each
server contract, 5.2; the cache's table keys and sequence resume, 5.3 and 5.4; the outbox,
5.5; the local event shape, the store slice and live updates, 5.7; component props, 5.8;
Inbox shapes, 5.9; the local verbs' argument schemas, 5.10.

**The sign-off points of server.md, "For the contract sign-off with d2".**

| Point | Answer |
|---|---|
| 1. Use-case numbers | Request R3: this document's ids, with the server's numbers beside them |
| 2. The finding `key` | Section 5.17: 32 hex characters; request R1 for the read route that lets two machines agree |
| 3. The normalised repository address | Accepted as written. brindle computes it as in 5.1 and sends nothing for a repository whose address does not fit the pattern |
| 4. The local WebSocket's message names, and `delivery` | Accepted as written; one client for both modes (5.3) |
| 5. The device cache table | Accepted as written; the machine's side is 5.15 |
| 6. The `restricted` preset table | Accepted, with request R4 (name the providers); the machine's side is 5.12 |
| 7. The masked marker | Request R2: `"v": 1` with `"masked": 1` |

### 6.2 How the server learns a session's repository, and the access check on links

server.md, "Settle 2". brindle sends the address of 5.1 in the session's status call (5.11)
and in `POST …/chat/repos` before a link is set (5.2). A repository without an address is
never sent, and its sessions are private. The access check itself is the server's.

### 6.3 Server search

server.md, "Settle 3". brindle searches the device cache first for chat (5.4) and calls the
server's search for the Library, rules and learnings, and for chat older than the cache
(5.10). The app's search box (c1) is device-only and says so.

### 6.4 The local delivery service and the local bus

server.md, "Settle 4". brindle's link speaks one set of message names for both delivery
modes and reads the address from the bootstrap (5.3). On the machine, the "local bus" is the
existing `bus` with one new kind, `chat.changed` (5.7).

### 6.5 The Library permission check on the server

server.md, "Settle 5". brindle shows what the server returns: a title and kind without
access, the content with it (`ChatLibraryLinkDTO.access`, 5.6), and offers Ask for access
(l2) through the existing Library access request (`request_access`, role `comment`), which
takes no reason; the author sees it as the existing `access_requested` Inbox row.

### 6.6 The restricted preset, with the daemon files a3 changes

server.md, "Settle 6", and section 5.12 above, which lists a3's daemon files.

### 6.7 Pooled review findings: mechanism, files and a test for r2

server.md, "Settle 7", and section 5.17. r2's files are in section 3; its tests are in
section 7 (`tests/test_learned_rules.py::test_r2_findings_upload_with_a_stable_key`).

### 6.8 Slack code location and account linking

server.md, "Settle 8": all of it is the server's. brindle (b2) has the Integrations card, a
link per channel, the linked mark in the header and the "via Slack" tag (5.6, 5.8); account
linking opens the address the server returns in the person's browser.

### 6.9 Front-end state and live updates; daemon routes; Inbox shapes; the two finish lines; retention and deletion; the attachment policy

| Part | Where |
|---|---|
| Front-end state and live updates beyond one slice and one bus event | 5.7 |
| Routes between daemon and app | 5.6 |
| Inbox data shapes | 5.9, with server.md, "The Inbox data shapes" |
| A finish line for "answer path reserved" | 5.13 |
| A finish line for "open conversation types" | 5.14 |
| Retention and deletion, including the device cache | 5.15 |
| How organization permission policy decides a supervisor's attachment | 5.16 |

### 6.10 Every worker's exact file list, and the order for every shared file

Section 3 (the lists, as corrected in part b), section 3.1 (the order and region of every
file two cards change) and section 7 (each card's confirmation). Of the files the plan names
for this item, brindle's are `InboxQueue.tsx`, `Organization.tsx`, `LibraryBoard.tsx` and
`ChatBox.tsx`, all in 3.1; `orgs.py`, `blob_store.py` and `requirements.txt` are the
server's and are in server.md, "Shared files".

### 6.11 Numbered use cases

Section 1 (`UC-01` to `UC-92`) and its coverage table, 1.7. The server's part is server.md,
"Settle 11"; request R3 asks that the final report use one set of ids.

### 6.12 Thread-pool rule 8: the daemon's server calls

Not one of the eleven, but the plan gives it to brindle to specify. The server's rules are
server.md, "Thread-pool rules, as route conventions". The machine's: every server call has a
limit and runs off the event loop; at most one catch-up fetch per conversation and four at
once; sends go through the ordered outbox, one at a time per conversation; a local route
that reads what the cache holds, or writes what the outbox carries, never waits on the
server. The routes marked **waits** in 5.6 each wait on a single server call, in a worker
thread (`asyncio.to_thread`) under `auth.TIMEOUT`, never on the event loop:

- c1: create a conversation; change a conversation's name or state; list, add and remove
  members; set a conversation's links (with the `POST …/chat/repos` before it); people.
- c2: change the person's profile (`PUT /v1/chat/me`).
- s2: Active work (`work`); rename a tag; read a session's log; delete a session's log; make
  a session private (its `log_delete`).
- l2: fetch a file not yet in the cache folder; a Library item's links.
- r2: read and save the board order; decide a suggestion.
- a3: list and read requests; act on a request (its outbox row's delivery pass); every
  outside-agent route.
- b2: every Slack route.

A call that runs past the limit answers the app with the client's timeout error and leaves
nothing half done: a read changes nothing, and an act's outbox row stays `waiting`. f3's integration check runs the link against the real transport of the local
backend and asserts the daemon's worker threads return (`scripts/team_chat_e2e.py`, section
J1, using the pattern of `scripts/thread_leak_probe.py`).

---

## 7. Cards: confirmed file list, the one failing test, checks also

For each card: its file list is the one in section 3 as it stands after part b (the changes
are marked there "part b"). Every file in those lists not marked (new) is on this branch.
The one test is written by part c, marked, and fails with the not-built marker until the card
is built; "checks also" are further named tests the card must also make pass, from the plan's
"checks also" for that card. A pytest test is named `path::function`; a vitest test is named
`path::test title`.

| Card | The one failing test | Checks also |
|---|---|---|
| f3 | `tests/test_chat_link.py::test_f3_offline_device_resumes_from_its_last_sequence_once_in_order` (fake transport, fake clock) | `tests/test_plan_outbox.py::test_f3_a_chat_send_goes_through_the_plan_outbox`; `tests/test_plan_outbox.py::test_f3_the_plan_sync_pass_leaves_chat_rows_alone` (a waiting chat row and a waiting plan row: `shared_reader.drain_pending` hands only the plan row's doc to the plan delivery, and the chat row is still `waiting` and unchanged after it); `tests/test_chat_link.py::test_f3_a_removed_member_fetches_nothing_and_the_cache_is_deleted`; `tests/test_chat_link.py::test_f3_a_session_type_conversation_is_cached_with_no_schema_change`; integration: `scripts/team_chat_e2e.py --card f3` (a message from one device reaches a second; the real-transport thread check) |
| c1 | `tests/test_routes_chat.py::test_c1_a_posted_message_shows_once_a_reply_is_in_its_thread_and_search_finds_only_synced` | `app/src/screens/Chat/Chat.test.tsx::c1 a message arriving by event shows in the open channel without a reload`; `app/src/screens/Chat/Chat.test.tsx::c1 a reply opens in the thread panel`; `tests/test_kb.py` keeps passing with the shared query helper |
| c2 | `app/src/screens/Chat/ChatMarks.test.tsx::c2 a mention raises the Inbox number, marks the channel and notifies; an ordinary message, a muted channel, a non-member mention and pause each behave as specified` | `app/src/screens/Inbox/InboxQueue.test.tsx::c2 each chat Inbox kind renders from its shape`; `tests/test_inbox_team.py::test_c2_chat_rows_come_through_the_existing_inbox_feed`; `app/src/screens/Inbox/notify.test.ts::c2 pause holds a notification and raises it when the pause ends`; journey: `app/e2e/chat.e2e.ts` |
| s2 | `tests/test_native_supervisor.py::test_s2_a_teammates_message_is_a_data_notice_that_unblocks_nothing_and_a_private_session_uploads_nothing` | `tests/test_mcp_server.py::test_s2_each_of_the_seven_verbs_is_in_the_mcp_server_and_the_native_tool_list`; `tests/test_session_log.py::test_s2_permission_request_is_published_and_the_answer_path_is_reserved`; `tests/test_session_log.py::test_s2_a_remote_message_reaches_a_cli_lead_through_wake_frame` |
| s3 | `app/src/screens/Session/Native/Conversation.test.tsx::s3 a Told-by card stays in view when its turn folds and a teammate reading sees no answer buttons` | `app/src/screens/Chat/ActiveWork.test.tsx::s3 Active work lists a teammate's session`; `app/src/screens/Chat/ActiveWork.test.tsx::s3 Tell and Check status work from a row`; `app/src/screens/Chat/ActiveWork.test.tsx::s3 the chip shows the tag and the goal`; `app/src/screens/Chat/ActiveWork.test.tsx::s3 a tag rename leaves earlier messages unchanged`; `app/src/screens/Session/Native/turns.test.ts::s3 a told card is not folded with its turn` |
| l2 | `tests/test_chat_library.py::test_l2_a_member_without_access_gets_title_and_kind_only_and_a_supervisors_attachment_waits_for_its_owner_or_the_policy` | `tests/test_knowledge.py::test_l2_a_recorded_decision_is_queued_for_the_library`; `tests/test_redact.py::test_l2_a_text_attachment_is_masked_before_upload`; integration: `scripts/team_chat_e2e.py --card l2` (a decision recorded on one machine is found in the Library from another) |
| r2 | `app/src/screens/Library/libraryStages.test.ts::r2 a card moved within its column keeps its place after reload and a drop on another column is refused` | `app/src/screens/Knowledge/KnowledgeScreen.test.tsx::r2 a suggestion card adds a team rule with a scope`; `app/src/screens/Settings/Organization.test.tsx::r2 the chat switches save`; `tests/test_learned_rules.py::test_r2_a_rule_change_pushes_the_index`; `tests/test_learned_rules.py::test_r2_findings_upload_with_a_stable_key`; `tests/test_learned_rules.py::test_r2_team_rules_enter_only_through_load_rule_packs`; `app/src/screens/Library/libraryStages.test.ts::r2 the board and Active work link both ways` |
| a3 | `tests/test_work_requests.py::test_a3_accepting_starts_a_session_under_the_restricted_preset_and_rejecting_sends_the_reason` (also: the session is started with no person prompt, its first message is brindle's, the request's text arrives as remote mail from `remote:agent:<name>` and is not the person's word, and no goal is set from it) | `tests/test_permissions.py::test_a3_the_restricted_preset_decides_as_its_table_says` (one parametrized table through the real hook entry: a read outside the worktree, a write without and with `write_files`, a push, a merge, an install and a fetch each under a kept caller rule that asks (deny, with no Allow once), a deploy command from 5.12's list (deny, whatever is answered: even a saved allow of that exact call does not reach it), a command the list does not recognise (ask the owner once; never saved), another MCP tool (deny) and one of brindle's own read-only tools (not refused), local Git (allow), a kept caller ask over a preset allow (ask), an unknown command (ask, once only), a worker of the session (deny, as its root)); `tests/test_work_requests.py::test_a3_a_second_accept_starts_nothing`; `tests/test_work_requests.py::test_a3_a_missing_preset_entry_stops_the_session` |
| b2 | `app/src/screens/Chat/Slack.test.tsx::b2 linking a channel marks its header and a message from Slack shows under the person's name tagged via Slack` | `app/src/screens/Settings/Integrations.test.tsx::b2 the Slack card connects and disconnects`; `app/src/screens/Chat/Slack.test.tsx::b2 unlinking a channel clears its mark` |
| z1 | `scripts/team_chat_e2e.py::test_z1_every_use_case_runs_against_the_real_server_code_with_no_skip` (every `UC` of section 1 against the real server code and a real local store; writes `docs/design/team-chat/e2e-report.md`), run by `scripts/team_chat_check.py --final` | `tests/test_team_chat_check.py::test_z1_no_stub_and_no_marker_remain`; `tests/test_routes_chat.py::test_z1_with_team_chat_off_no_chat_route_or_verb_is_reachable` (z1 adds it; the file is otherwise c1's and c1 is merged by then) |

z1's one test is a pytest function inside the journey driver, `scripts/team_chat_e2e.py`,
and not under `tests/`. It needs the server repository's code beside this one (the path in
the environment variable `BRINDLE_SERVER_REPO`), which the public test run does not have.
The normal run collects only `tests` (`testpaths` in `pyproject.toml`), so it never sees
this function; the checker runs it by its node id (`python -m pytest
scripts/team_chat_e2e.py::test_z1_…`), which pytest collects because the file is named. So
it needs no marker, and none is left behind when z1 removes the markers. Without the
variable the function fails with a message, and `--final` fails: it does not skip. The same
function is what `scripts/team_chat_e2e.py --all` runs from the command line. The AWS run
waits for access, as the plan says.

Unit tests use fakes and a fake clock: the fake transport and fake `ChatApi` live in the test
files of f3 and are imported by later Python tests; the app's tests use
`app/src/test/fakeDaemon.ts`, which c1 extends with the chat routes.

---

## 8. The stub convention for part c

Part c of card d2 builds the scaffold every build card starts from. It matches the server
repository's convention (server.md, "The stub convention"), with one addition for the app.

**The not-built marker.**

- Python: `src/brindle/chat_stub.py` holds `class NotBuilt(ServiceError)`, constructed as
  `NotBuilt(card, what)`, with code `not_built` and status 501. A stub's body is one line:
  `raise NotBuilt("f3", "chat_link.ChatLink.start")`. Because it is a `ServiceError`, a stub
  route answers 501 `not_built` through `_endpoint` with no other code.
- App: `app/src/chatStub.ts` holds `class NotBuilt extends Error` with the same two
  arguments. A stub component or function is one line: `throw new NotBuilt("c1", "ChannelView")`.
- Part c creates every file marked (new) in section 3 with its real names, signatures, props
  and DTO fields from section 5, and stub bodies. It does not stub a file that exists: a
  card's changes to existing files are the card's.
- A real implementation where a stub was expected is allowed; the checker only looks for
  what remains.

**The test marker.**

- pytest: `@pytest.mark.team_chat("<card>")`, registered in `pyproject.toml` under `markers`.
  `tests/conftest.py` deselects marked tests in `pytest_collection_modifyitems` unless the
  environment has `TEAM_CHAT_CHECK=1`, the way it deselects `brindle_ci` tests today. So the
  normal checks never run a test that is expected to fail.
- vitest: `teamChat("<card>")` from `app/src/test/teamChat.ts`, used in place of `describe`:
  `teamChat("c1")("ChannelView", () => { … })`. It is `describe` when `TEAM_CHAT_CHECK` is
  `1` and a describe that does not run otherwise, so `npx vitest run` passes over it.
- Playwright: `app/e2e/chat.e2e.ts` needs no marker; the normal app check runs only
  `e2e/flows.e2e.ts`.
- A card's finish line includes removing its own markers: the pytest decorator from its
  tests, and `teamChat("<card>")(` back to `describe(`.

**The checker:** `scripts/team_chat_check.py`, the same name, flags and exit codes as the
server repository's.

| Flag | Checks |
|---|---|
| `--phase N` with `N` one of `0`, `1`, `2`, `3`, `4`, `5`, `A`, `B` | For each card of the phase: every file in its list exists; no `NotBuilt("<card>"` remains in any file; its one test and its checks-also carry no `team_chat`, `skip`, `skipif` or `xfail` marker, call no `pytest.skip`, `xfail` or `importorskip`, use no `teamChat(`, `.skip`, `.todo` or `.runIf`, and pass with nothing skipped |
| `--final` | Every phase's checks; no `NotBuilt(` anywhere outside the two stub modules; nothing imports them; no `team_chat` marker or `teamChat(` use left; then z1's one test by its node id (section 7) |
| `--list` | Prints the card table |

- Phases: `0` the scaffold's own test (`tests/test_team_chat_check.py`: the card table at the
  top of the script matches sections 3 and 7 of this document, and every one test is
  collected under `TEAM_CHAT_CHECK=1`); `1` f3; `2` c1 and c2; `3` s2 and s3; `4` l2; `5` r2;
  `A` a3; `B` b2; `--final` adds z1.
- Exit status: 0 when every check passes, 1 when one fails (one line per failure: the card,
  the check, the file), 2 for wrong arguments.
- Each pytest test runs in a child process (`python -m pytest <node> -q -p no:cacheprovider
  -rA`) with `TEAM_CHAT_CHECK=1`, and each vitest test with `npx vitest run <file> -t
  <title>` in `app`; the outcome is read from the runner's report, not from the exit status
  alone, so a test that was deselected or skipped counts as a failure.
- The card table is one dict at the top of the script: per card, `phase`, `files`, `test`,
  `also`. A card that changes its file list changes its own entry.
- The checker is not part of the normal checks; the supervisor runs it at each phase's gate.
