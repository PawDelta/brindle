# Team chat mock-up: independent UI review

Reviewed file: `design/team-chat/team-chat.html`, as the signed-in user David, by clicking.

**What was actually rendered.** Microsoft Edge, headless, driven over the DevTools protocol with real mouse and key events (Playwright is listed in `app/package.json` but `app/node_modules` does not exist and there is no Node on this machine, so a small Python driver was used instead). Viewport height 900 px in every case.

| Width | Theme | Coverage |
|---|---|---|
| 1280 | dark | All 17 tasks, every screen, every control I could find |
| 1280 | light | Channel, Active work (incl. Finished), Tell drawer, Inbox, mention jump, thread panel, own session, Settings (both tabs), work request, @ menu |
| 720 | light | Channel, Active work, Ask drawer, thread, Inbox, work request, own session, rename dialog, Settings (both tabs, link form open), Members, @ menu |
| 720 | dark | Channel, Active work, Tell drawer, Inbox, own session, Settings (both tabs), thread, Members, work request |

The HTML source was not read. The theme was switched with the mock-up's own toggle (the page ignores the OS colour-scheme preference and always opens dark). Screenshots are in `C:\Users\David\AppData\Local\Temp\claude\s\480721314704\scratchpad\review-shots\`. No console errors, warnings or uncaught exceptions were reported in any run.

Outcome tally: completed easily 13, completed with difficulty 4, stuck 0, not possible 0.

---

## Task 1: Find out what Maya's supervisors are working on right now

Outcome: completed easily

First guess: "Active work" in the channel header. Correct. One click gives three rows for Maya with branch, last milestone and "Blocked on".

Hesitations:
- The page says "Every supervisor working in the `search` repository", but the header I clicked was on the `# search` channel. Channel and repository are used as if they were the same thing; nothing says so.
- `david.migrate` is shown as "working" with a purple dot while its "Blocked on" cell says "your approval to run on staging" in orange. The status and the blocker contradict each other. `maya.cache` in the same state reads "waiting on Maya". My own blocked supervisor should read "waiting on you".
- The legend at the bottom says "waiting on its owner"; the rows say "waiting on Maya". Two wordings for one state.
- Jon's row says "no sessions in this repository" in the middle of a list of people who do; it reads as an error until you work out it is a member list.

## Task 2: Find out whether Maya's cache work is finished, without disturbing anyone

Outcome: completed easily

First guess: read the `maya.cache` row. "waiting on Maya" plus "Blocked on: Maya: expire by TTL or by generation?" answered it. I then clicked "Ask about this" to check, typed "Is the cache work finished?" and pressed Enter.

Hesitations:
- Before clicking, nothing tells you that "Ask about this" is the safe button and "Tell" is the one that reaches the supervisor. They sit side by side, same style, no tooltip. The reassurance ("The supervisor is not interrupted and its work does not change") only appears after the drawer is open. A cautious user asked not to disturb anyone would not click either.
- "Ask about this": about what? The label does not say who answers. It reads as if it asks Maya or the supervisor.
- The answer did not answer the question. I asked whether it was finished; the reply began "It is waiting on Maya." No yes or no.
- The drawer covers the "Blocked on" column of the row it was opened from, which is the column I wanted to compare with.
- Clicking "Ask" with an empty box does nothing at all: no message, no shake, no focus change.
- The placeholder "What is it waiting on?" looks like a pre-filled question; I expected Enter to send it.

## Task 3: Tell Maya's cache session that the index lock change has merged

Outcome: completed easily

First guess: "Tell" on the `maya.cache` row in Active work. Correct. Typed the message, clicked Send.

Hesitations:
- After Send the app threw me out of Active work into `# search`, scrolled to my new message. No confirmation in the drawer first. I had to work out that the message with the "to maya.cache · Cache layer reader" chip was the result.
- Maya's earlier message to my supervisor carries a receipt line, "Taken as information by david.index". Mine has no receipt and no "delivering" state, so I cannot tell whether the supervisor received it.
- The drawer warns that the message "is posted in # search ... so the channel sees what it was told". That is important and it is the third line of small grey text under the box. A user who expects "Tell" to be private will miss it.
- "One short message" as placeholder: how short? No counter, no limit shown.

## Task 4: Send Maya herself a private message

Outcome: completed easily

First guess: "Maya Reyes" under DIRECT in the sidebar. Correct. Header reads "@maya · direct message, private to the two of you". Typed and pressed Enter.

Hesitations:
- There is no way to start a new direct message. No "+" beside DIRECT, no "Message" action on a person in Members, and clicking a person's name or avatar in the channel does nothing. I could message Maya only because a conversation already existed. Messaging Jon or Priya alone is not possible from this screen.
- No presence: I cannot tell whether Maya is around.
- Having just learned "Tell", I briefly looked for Maya under Active work, where her name is a heading and is not clickable.

## Task 5: Notify everyone in the search channel

Outcome: completed easily

First guess: type `@` in the channel box and look for `@channel` or `@everyone`. The menu offered `@here · notifies all 4 channel members`. Arrow down three times, Enter, typed, Enter. The sent message shows "@here · notified all 4 channel members".

Hesitations:
- `@here` is the last row under the heading PEOPLE. It is not a person.
- The first, pre-selected row of the menu is me ("David Lerner · @david · you"). Pressing Enter straight away mentions myself.
- "All 4 channel members": the menu lists three people. Members lists five (one "former member"). Priya is a member there but is not offered in the `@` menu. I could not work out who the four are, or whether I am one of them.
- Unclear whether `@here` also reaches supervisors, people on the Slack side, or people who muted the channel.
- No confirmation before notifying everyone.

## Task 6: Someone sent you a message meant for one of your sessions: pass it to the right one

Outcome: completed easily

First guess: Inbox. Second item: "Jon sent a message to @david · # search · pass it to a supervisor, or keep it", with buttons `index`, `migrate`, `Both`, `Keep to me`. Clicked `index`. Row changed to "Passed to david.index · see it in # search".

Hesitations and wrong guesses:
- Before going to the Inbox I looked at Jon's message in the channel and hovered it. Nothing appears on hover; there is no way to pass a message from where the message is.
- The buttons are bare tags (`index`, `migrate`) with no verb. The instruction is in the grey sub-line. "Pass to:" in front of the buttons is missing.
- One click, no undo. A mis-click on `migrate` is permanent.
- The result in the channel reads "Passed to david.index by David · taken as information". I own that supervisor. I expected my own pass to be an instruction, or at least to be asked which. Jon's message was a question ("can the rewrite keep the old doc ids?"); nothing tells me whether my supervisor will answer it, act on it or ignore it.
- "Keep to me" (tried after a reload) publishes "David kept this to himself" under Jon's message in the channel. The button gave no hint that the channel would be told, and the wording reads as an accusation.
- After passing, I opened the `index` session. The passed message is not in its transcript.

## Task 7: Read a long threaded discussion and reply to it

Outcome: completed easily

First guess: the purple "Cache ownership · 6 replies · 2 new" link under Maya's message. A panel opened on the right with the six replies and a "Reply in thread" box. Typed, Enter. Count went to 7.

Hesitations:
- The "2 new" replies are not marked inside the thread. No divider, no highlight. I had to guess which two.
- "linked to david.index · Search index rewrite" under the first message: linked how, by whom, with what effect? It looks like a link and is not clickable.
- With the panel open at 1280 px, the channel header breaks: "Active work / Threads / Members / Slack" wrap onto a second line under the channel description.
- There is no visible way to start a thread. No hover action on a message, no "Reply in thread" anywhere. Both threads exist already and have titles ("Cache ownership"); nothing shows where a title comes from.
- The "Threads" list in the header still said "last reply 10:31" after my 19:08 reply.
- No `@` menu in the thread reply box (typed `@maya`, nothing).

## Task 8: Open another person's supervisor transcript

Outcome: completed easily

First guess: click the `maya.lock · Search index lock` name on its milestone message in the channel. Correct. Banner: "Every member of # search can read this transcript. Only Maya can direct this supervisor or approve for it."

Hesitations:
- The supervisor name in the channel does not look clickable (plain text, no underline, no hover change I could see in screenshots). I clicked on a guess.
- The back button says "← Active work" although I came from `# search`. It took me to Active work, not back.
- No timestamps in the transcript.
- The header reads `brindle/index-lock ·• working`: a separator dot directly followed by the status dot.
- There is no message box (correct), but nothing says "read-only". The only actions are "Tell" and "Ask about this" in the far top right, a long way from where a message box would be.

## Task 9: Find and answer a permission request from your own supervisor. Can you approve one for someone else's supervisor?

Outcome: completed easily

Own request: the first Inbox row, "Run the migration against the staging index? · Permission request · david.migrate · your supervisor", with the command and Approve / Ask later / Deny. I also reached it from the sidebar session `migrate`, where the same card sits in the transcript. Clicked Approve. Both places updated to "Approved · david.migrate is running the migration on staging"; badge went from 3 to 2.

Someone else's: no. `maya.cache` is "waiting on Maya"; its transcript has no buttons and the banner says only Maya can approve. That is clear once you are in the transcript.

Hesitations:
- The sidebar gives no sign that `migrate` needs me. Its dot is the same purple "working" dot as `index`.
- "Ask later" is ambiguous: who asks whom? I clicked it after a reload. Result: "Set aside · david.migrate carries on with what it can and will ask again". The buttons disappear in the Inbox and in the session, the Inbox badge drops by one, and there is no way to answer the request now. I had to reload to get it back.
- Approve is one click with no undo for a command that writes to staging.
- "Only you see this request and only you can answer it" sits directly under "Members can read this transcript". Can members see the request in the transcript or not? The two lines disagree.
- In Maya's transcript the pending question is ordinary paragraph text inside a milestone message. There is no card saying "Waiting on Maya's answer; you cannot answer this". I inferred it from the absence of buttons.

## Task 10: Accept or reject a suggested rule

Outcome: completed easily

First guess: Inbox row "Rule suggestion: run the segment tests before changing index.py" → "Open". It jumped to the card in `# search`: "SUGGESTED RULE · SEEN ON 3 BRANCHES ... As a rule, every supervisor in # search would do it." Clicked Accept. Card: "Accepted · now a rule for every supervisor in # search". Reject (tried after reload) works the same way.

Hesitations:
- "Open" in the Inbox takes two clicks and a page change for a yes/no decision. The permission request above it has its buttons inline.
- My single click changed what Maya's supervisors do. Nothing said whether I am allowed to decide for the channel, whether others vote, or whether Maya is told.
- No confirmation and no undo.
- After accepting, there is nowhere to see the channel's rules. Not in the header, not in Settings.
- The Inbox row's avatar is `lo` (maya.lock). The rule is not from maya.lock.
- The accepted rule row keeps its "Open" button and stays under WAITING ON YOU.

## Task 11: Mute a noisy channel, and stop notifications for messages to your supervisors unless they need your decision

Outcome: completed with difficulty

Wrong guesses first: hovered `# billing` in the sidebar (nothing), clicked the `# billing` title in the header (nothing), looked through Active work / Threads / Members / Slack (no mute). Then tried the `david` chip at the bottom left, whose tooltip is "Your notification settings". That opens Settings → Notifications, with a "Mute" checkbox per channel and "Messages told to my supervisors: Always / Only when it needs my decision".

Hesitations:
- A chip showing my own name does not say "notifications". There is no bell anywhere. Without the tooltip I would have clicked the gear, which opens a different tab (Organization).
- Mute cannot be reached from the channel it applies to.
- `# billing` was already muted. Nothing in the sidebar shows that. After I muted `# search` too, the sidebar still looked identical.
- "Pause notifications" on: no indicator anywhere outside this page.
- "Only when it needs my decision": the transcript and channel both say teammates' messages are "taken as information". If they are only information, when would one need my decision? The option implies teammates' messages can create decisions for me, which nothing else on screen explains.
- Four control styles on one short page: radio buttons, checkboxes, a text button (Unfollow), a switch.
- There is no Save and no "saved" feedback; I assumed changes apply at once.

## Task 12: As an admin: turn team chat on or off, link a channel to Slack, and register an outside agent

Outcome: completed with difficulty

Gear → Settings → Organization. Four switches: Team chat, Agent transcripts, Slack, Outside agents.

- Team chat off: clicked the switch. It went grey. Nothing else changed. The sidebar still showed channels and direct messages, `# search` opened and its message box worked, and the three switches below it stayed on and enabled. I could not tell whether it had worked. No confirmation was asked for a switch that removes chat for the whole organization.
- Link a channel: "Link a channel…" reveals a row: channel dropdown, ⇄, "Slack channel, e.g. #eng-b" (placeholder cut off), "Link". Typed `#eng-billing`, clicked Link; a new line "# billing ⇄ Slack #eng-billing" appeared. The dropdown also offers `# search`, which is already linked. No Slack sign-in or authorisation step. Afterwards the `# billing` header still shows no "⇄ Slack" marker.
- Register an agent: typed a name, left "posts" and `# search`, clicked Register. A row "deploy-bot · posts in #search" appeared. No token, key or connection instructions: I do not know how the agent would actually connect.

Hesitations:
- "Changed by people whose role has chat_admin." Am I one? Nothing on the page or the profile chip says. Every control was enabled, so I assumed yes. `chat_admin` is an internal identifier, not a label.
- The gear opening "Organization" was a surprise; in the rest of the app the gear is the app's own Settings.
- "Unlink" and "Revoke" are quiet text buttons with no confirmation.
- `planner-bot · work requests` shows no channel; `ci-bot · posts in #search` does. "#search" here, "# search" everywhere else.
- Empty agent name: the helper line changes to "Give the agent a name." in the same grey as the helper it replaced. Easy to miss.

## Task 13: Respond to a work request from an outside agent

Outcome: completed easily

Inbox → "Work request: add a dry-run flag to the migration script · planner-bot · external · search · expires 5 Dec" → Open. A detail page: who is asking, repository, the request, "Allowed to do", expiry, Accept / Reject. Accept gives "Accepted · running as a restricted session of yours" and a collapsed "Status log · working". Reject gives "Rejected · planner-bot was told".

Hesitations:
- "Allowed to do" lists "Read files and run tests in that worktree". The request is to add a flag and edit the README. Writing files is not listed as allowed or forbidden. I could not tell what I was approving.
- The list mixes ticks and dashes. The last dash, "Any permission request comes to you; planner-bot sees status only", is not a restriction like the two above it.
- After Accept, "running as a restricted session of yours": no new session appears under SESSIONS and there is no link to it. The only way to see or stop it is the collapsed "Status log" on this page; "Stop" is hidden inside it.
- Why me and not Maya? The page does not say why this request came to David.
- Status log times (11:20, 11:21) do not fit the Inbox's "40m" or the rest of the day's clock.
- While this page is open nothing is highlighted in the sidebar.

## Task 14: See who is in a channel and how someone joins

Outcome: completed easily

`# search` → "Members". Top line: "People join by opening a session in this repository, by being added by a manager, or through a linked directory group." Each person has a reason: "manager · has sessions here", "has sessions here · you", "added by Maya", "group search-team", "former member".

Hesitations:
- "Add people" and "Link a group" are offered to me although only Maya is marked "manager". I typed `sam` and clicked Add: a new row "sam · added by David" appeared beneath the existing "Sam Okafor · former member". So a non-manager can add, the box is free text with no lookup, and it produced a duplicate.
- "manager" here, "chat_admin" in Settings. Two role words, no explanation of either.
- "former member" is listed among members, dimmed, with no explanation of what a former member can still see.
- Supervisors, `ci-bot` and people on the Slack side post in the channel and are not in Members. Priya is shown "via Slack" in the channel and as a group member with `@priya` here.
- No way to remove anyone, and no way to leave.

## Task 15: Work out, from the screen alone, what a teammate can and cannot do to your supervisor

Outcome: completed with difficulty

Where I found it: opening my own session `index` shows one grey line under the header: "Listed in # search. Members can read this transcript and tell it things; only you can direct it or approve for it." The transcript has a "TOLD BY A TEAMMATE" block: "Maya told this supervisor: '...' Taken as information."

Why difficult:
- The statement is the smallest, lightest text on the screen and looks like a caption. On Maya's transcript the same rule is a filled banner. My own supervisor, the one I care about, gets the weaker treatment.
- "Tell it things" versus "direct it" is the whole boundary and neither word is defined. The very next message in my transcript is my supervisor saying "I updated the reader fixture to version 2 segments" as a result of what Maya told it. On the evidence shown, a teammate's message changed what my supervisor did.
- I accepted a suggested rule in one click and it became "a rule for every supervisor in # search". That is a member changing other people's supervisors' behaviour. The session screen does not mention rules at all.
- Nothing shows whether I can stop teammates telling my supervisor things, short of making the session private, and there is no control on the session to make it private or to list it.
- "Private session. It has no tag, appears in no channel, and nobody else can read it" is clear, but I could not find how a session becomes private or stops being private.

## Task 16: Rename the short tag teammates use to reach one of your sessions

Outcome: completed easily

First guess: click the monospace tag (`index`) in the sidebar row. A "Session tag" dialog opened with the tag selected, a live line "Teammates address this supervisor as @david.index", and the rule "Lower-case letters, digits and hyphens, up to 16 characters." `Idx Main!` is refused with the rule in orange; `migrate` is refused with "Another of your sessions in # search already uses 'migrate'". `idx` saved. The header tag `david.index` opens the same dialog.

Hesitations:
- The tag does not look editable: no pencil, no underline, no hover change in the screenshots. The only clue is a tooltip. I clicked it because I had already seen the tooltip text; a mouse user who does not hover would look in a session menu, and there is none.
- Clicking the tag renames; clicking the goal next to it opens the session. Two adjacent targets in one row with different results, and no visual difference between them.
- Renaming rewrote history: Maya's 09:51 message now reads "to david.idx", as if she had addressed a tag that did not exist then. One line was missed and still says "Passed to david.index by David".
- No warning that teammates who remember `@david.index` will now get no match.
- The supervisor's two-letter badge changed from `in` to `id` as well, so its identity in every list changed.

## Task 17: Using only the keyboard in the message box, address one of Maya's sessions when you remember a word of its goal but not its tag

Outcome: completed with difficulty

Target: Maya's "Cache layer reader" session; remembered word "layer".

- First guess: `@layer`. No menu, no "no matches", nothing.
- Second: `@maya` shows Maya and, under "SESSIONS IN # SEARCH", her three sessions with goals. Arrowing to one would have worked here, but only because she has three.
- Third: `@maya.` narrows to the three sessions; `@maya.layer` shows nothing.
- Also tried `@cache`, `@bench`, `@reader`: nothing, although `cache` and `bench` are the actual tags.
- What worked: `@maya lay` (a space after the name). One row, Enter inserts `@maya.cache `, typed the message, Enter sent it with the "to maya.cache" chip.

Why difficult:
- The box says "type @ for a person or a supervisor", but a bare `@` lists only people. Supervisors appear only after a person's name is typed. Nothing explains the `person.tag` form or the space-then-word search.
- A query with no result shows no menu at all, so a wrong guess and a broken feature look the same.
- You must know the owner. "The cache session" cannot be found by `@cache`.
- Once picked, `@maya.cache` is plain text in the box. No chip, and none of the "Tell" drawer's warnings (taken as information, posted to the whole channel) before I press Enter.
- The same feature does not exist in a direct message or a thread reply: `@` there shows nothing.

---

## Most serious problems

1. **The screen states an authority rule and then shows it being broken.** "Only you can direct it" and "taken as information" sit next to a transcript in which my supervisor changed its work because of what Maya told it, and next to a one-click "Accept" that makes a rule for every supervisor in the channel, mine and Maya's alike, with no confirmation, undo, record of who decided, or place to see the rules. *Fix:* define the three levels on screen in one consistent place (read / tell / direct) with one sentence each; show in the transcript what the supervisor did with a told message as its own visible, owner-reversible step ("Acted on Maya's information: updated reader fixture · Undo / Don't act on teammates' messages"); make rule acceptance per owner ("Apply to my supervisors") or require a named role, show who accepted, and add a "Rules" entry in the channel header.

2. **Addressing a supervisor from the message box is guesswork.** Bare `@` shows people only and pre-selects yourself; `@cache`, `@layer`, `@maya.layer` return nothing and say nothing; only `@maya lay` works. No `@` menu at all in direct messages and thread replies. Nothing in the box warns that the message will be delivered to someone else's supervisor and posted to the channel. *Fix:* on bare `@` show people and "Sessions in # search" together; match the query against tag, owner and goal words in any order; show "No person or session matches 'layer'" when empty; never pre-select yourself; turn the picked target into a chip in the box with the line "Told to maya.cache as information · visible to # search" above Send; offer the same menu in threads, and say plainly in DMs that supervisors cannot be addressed there.

3. **Permission requests can be lost, and "needs you" is invisible outside the Inbox.** "Ask later" removes the buttons from both the Inbox and the session and drops the badge; there is no way to answer until the supervisor asks again. The blocked supervisor is labelled "working" in the header, sidebar and Active work. Approve is a single unconfirmed click. *Fix:* keep a set-aside request answerable ("Set aside · Answer now") and keep it counted, or move it to a visible "Later" group as the current Inbox does; give the session a "waiting on you" status and an orange sidebar dot; use the existing app's decision vocabulary and order (Deny / Allow once / Allow).

4. **Notification and admin settings are in places nobody would look, and their state is invisible.** Mute is reachable only through a chip showing your own name; the channel itself has no mute; a muted channel and paused notifications look identical to normal in the sidebar. The gear opens Organization, the chip opens Notifications. Turning Team chat off changes nothing on screen. Nothing says whether you hold `chat_admin`. *Fix:* add a bell/mute control in the channel header and a muted glyph on the sidebar row; show a "Paused" marker by the profile chip; when Team chat is off, disable the dependent switches, replace the chat sidebar sections with "Team chat is off" and ask for confirmation first; show "You are a chat admin" or disable the controls with "Ask an admin"; use one human role name.

5. **Inbox triage has unannounced public side-effects and no way back.** "Keep to me" posts "David kept this to himself" in the channel; `index` / `migrate` / `Both` are verbless, one-click and irreversible; my own pass arrives at my own supervisor only "as information"; handled rows stay under WAITING ON YOU with stale "Open" buttons; rows are not in time order (4m, 38m, 1h, 40m). *Fix:* label the group "Pass to:" and state the consequence under it ("The channel will see where it went"); drop the public "kept this to himself" line or reword it neutrally ("David will answer this himself"); give a 5-second Undo; let the owner choose "as an instruction" when passing to their own supervisor; move handled rows to a "Done today" group and sort by age.

## Visual design and clutter

- **Every message about a supervisor carries the full `owner.tag · Goal title` label.** In a short transcript the same 30-character label repeats on every turn (three times in six lines on my own session screen, where the header already says it). It is the single biggest source of noise. In a session's own transcript the badge alone would do.
- **Too many small type sizes.** I measured 18 distinct font sizes between 8.5 px and 22 px on the channel screen, most between 10 and 14 px. Timestamps, tags, sub-lines, chips and captions each have their own size. Three or four would do.
- **Monospace is used for seven different things:** tags, branches, timestamps, status words in the `@` menu, "milestone"/"external"/"private" markers, commands, and the "relay" line. It no longer signals "this is code or an identifier".
- **Grey captions carry the critical rules.** "Taken as information", "Only Maya can change what it works on", "It is posted in # search...", "Listed in # search. Members can read..." are all the lightest text on their screens.
- **Orange means three things:** unread/needs-you (badge, dots), mention highlight (`@david`, `@here`), and system cards (OVERLAP, SUGGESTED RULE, PERMISSION REQUEST). The overlap notice, which is only informational, looks as urgent as a permission request.
- **System cards are inserted into the conversation without an author or time** (OVERLAP, SUGGESTED RULE). The overlap card appears directly under Jon's message as if it were part of it.
- **Wide screens are left-heavy.** At 1280 the Threads list, Members and Inbox are rows stretched to 860 px with the action ("Open") far from the title, and half the screen is empty. Active work puts "Tell / Ask about this" at the far right, 500 px from the row name.
- **The Active work row is a three-column label/value grid with all-caps micro-labels repeated on every row** (BRANCH, LAST MILESTONE, BLOCKED ON five times). A table with one header row would halve the ink.
- **Avatars:** people are circles, supervisors are rounded squares with two lowercase letters taken from the tag (`lo`, `ca`, `be`, `in`, `mi`), outside agents are dashed squares. Two letters from a tag are not recognisable (`in`, `id`, `mi`), and they change when the tag is renamed.
- **"relay · supervisor ⇄ reviewer · 4 turns"** is unexplained jargon at the foot of the transcript, and the same four turns appear in both of my sessions.
- **The Settings page** mixes radios, checkboxes, text buttons and switches within one screen height.

## Consistency with the current app

Compared with `app/src/styles.css`, `components/Sidebar.tsx` and `screens/Inbox/*`.

- **Colours and fonts match** the app's tokens (canvas, ink, fawn green, sap orange, branch purple; Geist and Geist Mono) in both themes.
- **Corner radii do not.** The app defines 2 px and 4 px only (`--r-sm`, `--r`, `--r-lg` are 2/4/4). The mock-up also uses 6 px on 41 elements (composer, cards, menus, drawers).
- **Sidebar is a different object.** The app's sidebar is 352 px wide with a "New session" button, sessions grouped under their project, agents nested under each session, close/continue controls, PR and check marks, a running-agents count, Library, Terminal, and a profile pill that opens Account › Usage. The mock-up's is 264 px, a flat list of three sessions with none of those, and adds Channels and Direct above them. It does not show where the existing things go. There is no way to start a session from the mock-up.
- **The profile pill changes meaning.** In the app it opens Account › Usage. Here it opens notification settings.
- **The gear changes meaning.** In the app it opens Settings. Here it opens the organization's chat admin tab.
- **Inbox headings match** ("Waiting on you", "From the team"). The rows do not: the app's rows have "Later" with a menu, "Done", "Open session ↗", keyboard hints (H, E, ⏎) and a count beside each heading. The mock-up has none of these and handled rows never leave.
- **Permission wording differs.** The app uses "Deny / Allow once / Allow" and question titles such as "Allow pushes into main?". The mock-up uses "Approve / Ask later / Deny", in the opposite order, with the primary action first.
- **Status vocabulary differs between screens of the mock-up itself:** "working" for a supervisor that is blocked on me; "waiting on Maya" versus "waiting on its owner".
- **Theme.** The mock-up always opens dark and forgets the choice on reload. The app's stylesheet follows the OS preference by default.
- **Session screen.** The mock-up's session view is a chat transcript with a one-line box. I did not see the app's session furniture (agents, checks, PR, plan, diff) or where it would sit beside this.

## Narrow width and dark mode

Rendered at 720 px in both themes and 1280 px in both themes.

- **1280, thread panel open (both themes):** the channel header wraps. The four header buttons drop to a second line below the channel description and the header grows taller. This is the default layout on a common laptop width.
- **720:** no horizontal scroll on any screen; the thread becomes a full page with a back button; Active work rows stack vertically; the work request stacks its labels. These hold up.
- **720, sidebar:** stays at 212 px, 30% of the window, and never collapses. Session goals are cut to "Search index rew…", "Index migratio…", "Tokenizer scratc…". The tag survives but the goal, which is what tells sessions apart, does not.
- **720, channel:** the channel description disappears from the header with no other way to read it. The channel opened part-way up its history: the newest item (the suggested rule with Accept / Reject) was about 140 px below the visible area, behind the message box, with no "new messages below" marker. Re-opening the channel did not fix it.
- **720, drawers:** Tell and Ask cover the whole content area except a 70 px strip, so the row you are asking about is hidden.
- **720, Settings → Slack:** the placeholder is cut to "Slack channel, e.g. #eng-b"; the Register button wraps onto its own line below its checkboxes.
- **Dark:** readable throughout. The lightest grey captions (the authority lines, "Taken as information", timestamps) are the weakest text and carry the most important rules. The drawer scrim dims the page so far that the row behind is hard to read.
- **Light:** the orange "2 new" and mention chips turn brown and lose their "new" signal; the permission card becomes a dull pink-grey block that looks disabled. The green outcome lines ("Approved · ...", "Accepted · ...") are thin dark green on grey and easy to miss.
- **Both:** the theme toggle and gear are 28 px icon-only buttons side by side at the bottom of the sidebar.

## What a user could misunderstand about who can direct or approve for a supervisor

- **That "Tell" is harmless.** The wording says "taken as information", but the only worked example on screen shows the supervisor changing code because of it. A user will conclude either that Tell is a polite way to give orders, or that their own supervisor can be steered by any channel member.
- **That "Tell" is private.** It looks like a side drawer to one supervisor. The message is posted to the whole channel; that is said in the third grey line.
- **That "Ask about this" contacts Maya or interrupts her supervisor.** The safe action has the more intrusive-sounding name, and the explanation is hidden until after the click.
- **That accepting a suggested rule only affects me.** One member's click makes "a rule for every supervisor in # search". This is direction of other people's supervisors by any member, and it contradicts the Settings banner "No role can direct or approve for someone else's supervisor".
- **That accepting an outside agent's work request lets that agent act for me.** "The work runs as a session of yours" and "Any permission request comes to you" make me the approver for work I did not write, with an unclear allowed list.
- **That passing a message to my own supervisor instructs it.** The result says "taken as information", the same as a stranger's message.
- **That members can see my pending permission request.** "Members can read this transcript" and "Only you see this request" appear on the same screen.
- **That admins or managers can override.** "manager" on Maya's row and `chat_admin` in Settings suggest extra power over supervisors. The denial is one sentence on the Organization tab that most members will never open.
- **That someone else might approve while I am away.** Nothing on the request says what happens if I never answer, and "Ask later" makes it vanish.
- **That `@here` commands supervisors.** The notice says "notified all 4 channel members" and does not say whether supervisors, which post in the channel like members, received it.
- **That a "former member" or a Slack-side reader can read transcripts.** Members lists a former member; the Slack note says "channel messages only", but told-messages and supervisor milestone posts are channel messages.

## Things that do not work

Console: no errors, warnings or uncaught exceptions in any run.

Dead or missing:
- Message hover: no actions on any message (no reply-in-thread, no pass, no copy). Threads cannot be started.
- People's names and avatars in the channel and in Active work are not clickable.
- "linked to david.index · Search index rewrite" in a thread looks like a link and does nothing.
- No way to start a new direct message.
- `@` in the direct-message box and the thread reply box opens nothing.
- "Ask" with an empty question does nothing and says nothing. (Empty "Link" in Settings was clicked once; no feedback was seen.)
- The `# billing` and `# search` titles in the header are not clickable (no channel details).
- Theme choice is lost on reload; all state resets on reload.

Broken or inconsistent states:
- Team chat switch off: chat remains fully usable; dependent switches stay on.
- "Ask later" on a permission request: buttons gone in Inbox and session, badge decremented, no way to answer.
- Back button on a transcript opened from the channel says and goes to "Active work".
- Sending a "Tell" from Active work navigates away to the channel.
- A passed message does not appear in the receiving session's transcript; my sent "Tell" never gets a "Taken as information" receipt.
- Members → Add accepts any free text from a non-manager and created "sam · added by David" beside "Sam Okafor · former member".
- After linking `# billing` to Slack in Settings, the `# billing` header has no Slack marker; the link dropdown offers the already-linked `# search`.
- Accepted work request: no session appears in the sidebar; "Stop" is inside a collapsed section.
- Renaming a tag rewrites it in old messages, except one line that keeps the old tag ("Passed to david.index by David").
- Threads list shows "last reply 10:31" after a later reply; the "2 new" replies are not marked in the thread.
- "@here · notifies all 4 channel members" against 3 people in the `@` menu and 5 rows in Members.
- The same "relay · supervisor ⇄ reviewer · 4 turns" block, with the same content and the same open/closed state, appears in both of my sessions.
- Handled Inbox rows (accepted rule) keep a live "Open" button under WAITING ON YOU.
- `david.migrate` shows "working" while blocked on my approval.
- Messages I sent are stamped with the real clock (19:07) among mock times (10:55), and the work request log uses 11:20.
- At 720 px the channel opens short of its newest content.
- With the thread panel open at 1280 px the channel header wraps to two lines.
