# Team chat: decision log (brindle half)

Each decision taken alone while building, as the process asks: the question, what was chosen,
the alternative rejected, and why. Where the mock-up and the plan disagree, the plan wins and the
difference is recorded here (marked **Mock-up vs plan**). The pawdelta-web half keeps its own
log beside `server.md`.

## Phase 0 review: passed

Recorded by the supervisor on 2026-12-09, at the top so it is found first. Round 1 of the
independent review failed this half with four blocking and eleven non-blocking findings
(`phase0-review.md`). All fifteen were fixed in commit c0667216 ("Phase 0 review, round 1" at
the end of this log gives each outcome). The same independent reviewer then re-reviewed only the
fixes: all fixed, no new blocking finding, and `spec.md` agrees with the server specification on
each of the five contract requests (R1 to R5). The server half passed separately; its own log
records that. Phase 1 may start.

Carried forward:
- **For the person, open.** A restricted session refuses a named list of deploy commands; a
  deploy command the list misses asks the owner once and is never saved. That narrows the plan's
  "never deploy, whatever is answered". The supervisor has asked the person whether to accept it.
- **For a3.** The spec's first-message sender and a3's test (`sender_id is None`) were aligned in
  the fix branch after the re-review.

## Card d2, part a (2026-12-08 and 2026-12-09)

### The person's decisions, passed on by the supervisor

**D-01. No outside security review.** The person removed it from the plan. preflight.md does not
list it, and no use case waits on it.

**D-02. Work requests are an ordinary feature, off by default.** The person decided they are no
longer a labelled preview waiting on a review: they sit behind an organization setting that is
off by default. Use cases UC-31, UC-41 to UC-44, UC-53 and UC-91 are written that way.

### Decisions taken alone

**D-03. Which copy of the mock-up and check script to take.**
- Chose: the mock-up from `origin/design/team-chat` (`design/team-chat/team-chat.html`), byte-for-byte
  the same as the copy beside the plan; the check script as the copy beside the plan, which is newer
  (it already points at `mock.html`). Moved with `git mv`, so their history follows them.
- Rejected: writing the files afresh.
- Why: the task says to take the newer copy; the two mock-ups are identical, and `git mv` keeps history.

**D-04. The check script's `--review` mode is kept as it is.**
- Chose: keep the newer script unchanged. Its `--review` mode looks for
  `design/team-chat/team-chat-review.md` at the repository root, which is not on this branch (the
  review stays on the design branch), so `--review` reports the file missing here.
- Rejected: moving the review file in, or deleting the `--review` mode.
- Why: the task moves only the mock-up and the check script, and the finish line runs the default
  mode, which passes (`OK mock.html`). Changing the script would leave it different from the copy
  beside the plan.

**D-05. Pull request 610's files are listed as confirmed, not provisional.**
- Chose: treat its files as on the base branch.
- Rejected: marking them provisional, as the plan says to do until it merges.
- Why: preflight found it merged (`4813e51d ... (#610)`), with every file the plan names present.

**D-06. The daemon's chat routes go in `src/brindle/daemon/routes_chat.py`, not `src/brindle/web/`.**
- Rejected: `src/brindle/web/` as the plan's c1 file list says.
- Why: the app talks to the daemon in `src/brindle/daemon/` (Starlette, a `routes_*.py` module per
  family, registered in `daemon/app.py`). `src/brindle/web/` is the `brindle web` browser dashboard.
  `src/brindle/web/chat.py` stays in s2's list for marking the sender kind on its send.

**D-07. c1 extracts the shared card from `MessageView`.**
- Chose: c1 extracts the report card into `ReportCard.tsx` with no change in behaviour; s3 adds the
  "told" member to it.
- Rejected: leaving the extraction to s3, as the reuse strategy's ordering suggests.
- Why: c1 is the first card that needs it (system cards and the message row), and PR 610 has merged,
  so its files are no longer moving.

**D-08. l2's composer control goes in `Composer.tsx`, not `ChatBox.tsx`.**
- Rejected: l2 changing `ChatBox.tsx`, as the plan's l2 list says.
- Why: c1 splits `ChatBox` into an agent-free `Composer.tsx` and the session wrapper; the add
  control belongs to the core used by channels. `ChatBox.tsx` then has one writer (c1).

**D-09. s2 does not change `redact.py`; s3 does not change `ChatPane.tsx`.**
- Rejected: keeping both files in those cards' lists, as the plan has them.
- Why: native events are already masked before they are written, so the upload imports `mask`
  unchanged; a teammate's note in a terminal session is typed into the pane by the daemon
  (`wake.py`, `agents.py`, s2), so `ChatPane.tsx` needs no change. If either turns out wrong, the card
  adds the file and says so here.

**D-10. Later cards add their own files and touch shared files only at a dispatch point.**
- Chose: chat rows in `ChatRows.tsx` (c2), Library rows in `LibraryRows.tsx` (l2), the work-request
  row in `WorkRequestRow.tsx` (a3), outside agents in `OutsideAgents.tsx` (a3), message kinds as one
  case each in `MessageRow.tsx`.
- Rejected: each card editing `InboxQueue.tsx`, `Organization.tsx` and `MessageRow.tsx` throughout.
- Why: the tracks (a3, b2) can merge out of phase order; small, separate edits keep their rebases
  trivial.

**D-11. One journey driver, `scripts/team_chat_e2e.py`, on the pattern of `scripts/live_two_daemons.py`.**
- Rejected: building the real-server journeys on the Playwright suite.
- Why: the Playwright suite runs the app over a fake daemon (`shots/preview.html`), which cannot carry
  a message between two real daemons; `live_two_daemons.py` already starts the real server code from
  brindle and two pinned daemons, and passed in preflight. Playwright (`app/e2e/chat.e2e.ts`) checks
  screens.

**D-12. Native sessions in the journeys run on the local Ollama model.**
- Rejected: an Anthropic API key (none is stored) or a cloud provider.
- Why: preflight proved `qwen3-coder:30b` answers locally at no cost, and the drawn view (where the
  "Told by" card is drawn) needs a native session. Claude Code sessions cover the terminal form.

**D-13. The Inbox remembers the last filter (UC-83).**
- Chose: build it in c2, per person on the device (`app/src/store/storage.ts`).
- Rejected: leaving it out.
- Why: the plan lists it as not done in the mock-up and nowhere rules it out; it is a few lines and
  removes a repeated click. It changes no promise to users.

**D-14. The Notifications tab is the first tab of Settings.**
- Rejected: placing it after General.
- Why: the plan says notification settings are the first tab, behind the gear. **Mock-up vs plan:**
  the mock-up draws settings as horizontal tabs; the app's settings rail is used.

**D-15. a3's restricted session is a new preset beside the existing ones.**
- Chose: one more entry in `PRESETS` in `src/brindle/permissions.py`, used only for sessions
  started from an accepted work request; its rules are defined in part b's contracts.
- Rejected: a separate permission mechanism.
- Why: presets already map to rules and groups (`preset_rules`, `preset_groups`); adding a value is
  the plan's rule for reuse.

**D-23. The documents are force-added to git.**
- Chose: `git add -f docs/design/team-chat/...`, as the existing `docs/design/jobs.md` and
  `docs/design/plan-versions.md` were.
- Rejected: changing `.gitignore`, which ignores `docs/*` ("private, kept local for now") except
  one file.
- Why: the process wants these documents tracked in `docs/design/team-chat/`, and changing what the
  repository ignores is outside this card. Later cards adding files here (for example
  `e2e-report.md`) need `-f` too. A `.gitignore` exception for `docs/design/team-chat/` would remove
  that step; it is left to the supervisor.

**D-16. The size estimate splits c1 if needed.** c1 is estimated at about 2,800 lines added. If it
proves too large for one branch, it splits under its card into routes and store first, screens
second (spec.md, section 4). No plan revision is needed.

### Mock-up vs plan (the plan wins)

**D-17. Taking and accepting a plan on the board.** The mock-up shows "Take it" and accepting a
request to take a plan, with "you own this plan now". The plan builds those under a separate
plan-ownership plan. This build sends the message only (UC-48, UC-49); UC-50 records "Take it" as
not built, and z1 lists the difference.

**D-18. Team rules in the Library.** The mock-up has Board and Team rules as header tabs; the plan
puts Team rules in the Library's rail beside Decisions (UC-45, UC-88).

**D-19. The Library's place in the sidebar.** The mock-up shows a Library row near the top; the app
keeps the Library button at the sidebar's foot (UC-87).

**D-20. Renaming a session's tag.** The mock-up renames in a modal; the app renames inline in
`SessionContext.tsx` (UC-30).

**D-21. House style.** Where the mock-up draws a centred confirm, toasts, a single-line message
input, ages like "4m", organization switches that apply at once and simpler board tiles, the app's
own patterns are built: confirms in place, an inline status line, a growing text area, "4 min",
Change then Save for everyone, and the app's board card with a position number and footer actions
(UC-89, UC-34, UC-46).

**D-22. Permission request buttons.** The mock-up's Deny, Allow once and Allow under a question, with
a quiet Later, are what the plan settled after the review; the app's existing `PermissionCard`
wording and order are kept (UC-24).

## Card d2, part b (the contracts)

Decisions taken alone while writing sections 5 to 8 of spec.md, after reading server.md.

**D-24. The stub convention mirrors the server's, with a second marker for the app.**
- Chose: `src/brindle/chat_stub.py` with `NotBuilt(card, what)` as a `ServiceError` (501
  `not_built`); `app/src/chatStub.ts` with the same class for the app; the pytest marker
  `team_chat("<card>")` deselected unless `TEAM_CHAT_CHECK=1`; for vitest a `teamChat("<card>")`
  wrapper around `describe`; `scripts/team_chat_check.py` with the server script's flags and exit
  codes.
- Rejected: `xfail` or `skip` on the not-yet-passing tests; one Python-only marker.
- Why: a skipped or expected-failure test passes the normal checks for ever if nobody removes it.
  A marker the checker greps for cannot be forgotten. Half the cards are app-only, so the app needs
  its own marker and its own stub error.

**D-25. The one failing test of an app-only card is a vitest test; of a daemon card, pytest.**
- Chose: c2, s3, r2 and b2 name a vitest test; f3, c1, s2, l2 and a3 a pytest test. c1's is at the
  daemon (the real cache and outbox with a fake server), with the app's half as "checks also".
- Rejected: a pytest test for every card.
- Why: the plan's test for c2, s3, r2 and b2 is about what a screen shows, and those cards change
  little or no Python. c1's "shows once" and "found only when synced" are decided in the daemon.

**D-26. Every card's one test lives in a file only that card changes.** Part b added
`ChatMarks.test.tsx` (c2), `ActiveWork.test.tsx` (s3), `tests/test_chat_library.py` (l2),
`tests/test_work_requests.py` (a3) and `Slack.test.tsx` (b2) to the file lists. Rejected: putting
them in existing shared test files. Why: no test file then needs a merge order.

**D-27. z1's one test is a pytest function in the journey driver, outside `tests/`, and it fails
without the server repository.**
- Chose: `scripts/team_chat_e2e.py::test_z1_every_use_case_runs_against_the_real_server_code_with_no_skip`,
  run by `scripts/team_chat_check.py --final` by its node id, with the server code's path in
  `BRINDLE_SERVER_REPO`; without it the function fails.
- Rejected: a test under `tests/` that skips when the server code is absent; a test under `tests/`
  kept behind the `team_chat` marker for ever.
- Why: this repository is public and the server's is not, so the public test run cannot have it; a
  skip would let the final gate pass with nothing run. The normal run collects only `tests`
  (`testpaths`), so a function in `scripts/` is never collected by it and needs no marker, which z1
  removes at the end.

**D-28. The seven local verbs are named `team_…`.**
- Chose: `team_search`, `team_read`, `team_list`, `team_propose`, `team_post_message`,
  `team_send_work_request`, `team_request_status`, one function each in a new
  `src/brindle/chat_verbs.py`, registered in the MCP server and the native tool list.
- Rejected: the hosted names as they are (`search`, `read`, `list`).
- Why: brindle's local tools already include `kb_search`, `decisions`, `read_messages` and
  `send_message`; bare `search` and `read` beside them invite the wrong call. server.md already
  names `team_search`, `team_read` and `team_list` as its fallback, so the two sides can converge.

**D-29. A supervisor acts on a work request through `team_request_status`.**
- Chose: an optional `action` argument (`question`, `answer`, `complete`, `fail`, `reject`) on the
  seventh verb; the daemon refuses it from a session the request does not concern and never sends
  `accept`.
- Rejected: an eighth verb.
- Why: server.md's matrix lets a supervisor take those actions, and the plan fixes the verbs at
  seven. The hosted schema for outside agents is unchanged.

**D-30. The restricted preset is a session preset, not a fifth personal preset (replaces D-15).**
- Chose: `SESSION_PRESETS` in `src/brindle/permissions.py`, apart from `PRESETS`; the session's
  preset is an entry in the person's permission store keyed by the session's root id, looked up
  inside `decide` and `decide_all` from the `session` argument every caller already passes.
- Rejected: a fifth entry in `PRESETS` (D-15); a keyword passed by each call site; a database mark
  read by each caller.
- Why: `PRESETS` is what Settings offers a person, and `restricted` must never be pickable or
  replace their own. There are about a dozen calls of the decision in four modules; a lookup inside
  the decision covers all of them and any added later, where a keyword per call site can be missed.
  `decide` has no database handle, and it already reads the store.

**D-31. a3's file list changed.** Out: `src/brindle/spawn.py`, `tests/test_spawn.py`,
`src/brindle/daemon/routes_actions.py`. In: `src/brindle/service/sessions.py`,
`src/brindle/pro/session_log.py`, `tests/test_work_requests.py`. Why: `spawn.py` launches job
processes and knows nothing of sessions or presets (checked in the code); the session start is
`service.sessions.start`; the Settings preset route does not change under D-30.

**D-32. A restricted session runs only on a provider brindle's permission decision covers.**
- Chose: the accept route picks such a provider, or refuses locally and leaves the request
  `submitted`. Requested of server.md as R4.
- Rejected: starting on the person's default whatever it is.
- Why: a preset brindle cannot enforce is not a preset.

**D-33. The device id is derived from the install's existing signing key.**
- Chose: the first 32 hex characters of the SHA-256 of the Ed25519 public key in
  `src/brindle/pro/audit_chain.py`.
- Rejected: a new random id in a new file.
- Why: brindle has no device id today (checked). server.md wants both an id and that public key;
  deriving one from the other means one secret, one file, and an id that cannot drift from the key.

**D-34. The repository address is `normalize_remote` in lower case, or nothing.**
- Chose: the whole address lower-cased; a repository whose address does not match server.md's
  pattern has no address and its sessions are private.
- Rejected: sending a hash for odd addresses.
- Why: `normalize_remote` lower-cases only the host, and server.md asks for the whole. A session the
  server cannot place by repository must not be shown.

**D-35. The pooled finding key.**
- Chose: 32 hex characters from the repository address and an anchor: the rule id when the group is
  tied to a rule, a pooled key the grouping matched, else the normalised title. Requested of
  server.md as R1: a read of a repository's pooled keys and summaries.
- Rejected: a hash of the finding's text.
- Why: review prose differs on every machine; the same problem only gets the same key if the second
  machine can see the first's. Without R1 the fallback still pools findings tied to a named rule.

**D-36. The masked marker is `"masked": 1` beside `"v": 1`** (R2). The native event schema has no
such field today; the uploader adds it after masking again. Rejected: treating `v` alone as the
marker, which says nothing about masking.

**D-37. One `chat.changed` bus event with a `what` field, and no text in it.** Rejected: one event
kind per change. Why: the plan allows one bus event; a thin payload keeps message text out of the
event log and makes the app read from the daemon's cache, so there is one path for content.

**D-38. The outbox gains a `kind` column and a `deliver_chat` function; the plan path is not
rewritten.** Rejected: folding chat into `deliver`. Why: `deliver` carries the plan's search for an
unconfirmed thread, which chat does not need because the server answers a repeated idempotency key
with the first result. Sharing the table, the lock and the states is the reuse; the plan's own
behaviour does not change.

**D-39. Three local routes wait for the server** (create a conversation, change the handle, accept
a request); every other write is queued. Why: each of the three has nothing to show until the
server has answered (an id, a refusal of a taken handle, the preset to start under).

**D-40. A canceled request or a revoked agent does not stop the local session by the server's
word.** The owner is told in the Inbox and stops it themselves. Why: the plan gives Stop to the
owner alone, and a remote event that stops local work is a remote control path.

**D-41. The generated API schema files are shared files with an order** (`api-schema.json`,
`schema.ts`): the later card regenerates after it rebases. Part a mentioned them without an order.

**D-42. Use-case ids.** Requested of server.md as R3 that the final report use spec.md's `UC-nn`
ids, with the server's numbers kept beside them.

**D-43. `routes_chat.py` and `dto.py` were added to l2's and r2's lists**, since section 5.6 gives
both cards routes of their own (files, Library links, the board order, the suggestion decision).

## The supervisor's decisions

**D-44. Team chat is built on top of plan ownership.** The plan-ownership session (pull request
640, open) holds `pyproject.toml`, `libraryStages.test.ts` and other files chat's cards change.
Its branch, `brindle/session-6`, is merged into the Team chat session branch, so chat's edits
come after its edits and Team chat's pull request merges after 640. Rejected: waiting for 640
to merge before any client code, which stops the build on a review that is not this plan's.
The server repository made the same choice (its decision 56).

## Card d2, part c (the scaffold and the thin slice, 2026-12-09)

**D-45. The Team chat message DTO is `ChatPostDTO`, not `ChatMessageDTO`** (spec.md, six places).
`service/dto.py` already has a `ChatMessageDTO`: the session chat's input. Rejected: renaming the
existing one, which is in a file another session holds and in the generated schema.

**D-46. `src/brindle/pro/chat_link.py` is in the lists of c1, c2, s2, l2, r2, a3 and b2**, with a
row in section 3.1 (f3 → c1 → c2 → s2 → l2 → r2 → a3 → b2). Section 5.2 gives each of those cards
`ChatApi` methods of its own, and a file not in a card's list may not hold its `NotBuilt` marker.
Part c stubs each card's methods under a `# <card>` comment in the class.

**D-47. `src/brindle/chat_verbs.py` is in r2's list** and its 3.1 row reads s2 → l2 → r2.
`team_propose` is s2's (it dispatches on its area); the rules and learnings areas are r2's
`propose_rules`, as the Library area is l2's `propose_library`.

**D-48. Part c writes no Python DTO classes.** The DTOs belong in the existing `service/dto.py`,
a file c1 and later cards change (section 3.1) and part c may not stub. Their fields are written
once, as the TypeScript interfaces in the new `app/src/store/chat.ts` (with the `Who` type section
5.8 uses), which each card mirrors in `dto.py` as it adds the routes.

**D-49. `CHAT_ROUTES` is not registered**: `routes_chat.py` holds every route as a stub, but
`daemon/app.py` registers the module (c1). The c1 test builds its own app from `CHAT_ROUTES`.

**D-50. The cache's tables are created by `chat_cache.ensure(db)`** until f3 moves them into
`db.SCHEMA` (db.py is f3's, under another session's hold). The DDL is section 5.4's, in
`chat_cache.TABLES`.

**D-51. The thin slice runs with no change to an existing source file.** The journey driver,
`scripts/team_chat_e2e.py`, starts each daemon through a launcher in its own process that pins the
run's signing key (as `scripts/live_two_daemons.py` does), wraps `lifecycle.start_live_docs` to
start the chat link beside the live docs manager, and adds two routes for the driver
(`/v1/team-chat-slice/send` and `/state`) to `daemon.app.ROUTES` before the app is built. f3
replaces the wrap with `start_chat_link(state)` in `lifecycle.py` and the routes with c1's. Each
run makes its own folder, starts its own copy of the server's local backend
(`scripts/brindle_local_backend.py` from `BRINDLE_SERVER_REPO`, with the nearest `.venv` at or
above it, or `BRINDLE_SERVER_PYTHON`) on a free port, and two daemons with their own homes and
ports, signed in as the seed's owner and member with the chat org's entitlement. Checked: the two
links subscribe; the owner's message reaches the member's cache once, after exactly one thin event
and one fetch by sequence; the same idempotency key again is a duplicate and publishes nothing.

**D-52. f3's real code built for the slice** (the rest of f3's functions are `NotBuilt("f3", …)`):
- `chat_cache`: `device_id`, `ensure`, `conv_row`, `note_head`, `apply_events`, `messages`.
- `pro/chat_link`: `channel`, `person_channel`, `ChatError`, `ChatApi.__init__`, `ChatApi._call`,
  `ChatApi.events`, `ChatApi.send`, `ChatTransport.connect`, `ChatLink.__init__`, `ChatLink._db`,
  `ChatLink.follow`, `ChatLink.handle`, `ChatLink.on_thin_event`, `ChatLink.catch_up`,
  `ChatLink.stop`. `ChatLink.subscribed` (the conversations the socket confirmed) is one addition
  to section 5.2, which the driver waits on before sending.
f3 still owns them: it may change any of them, and its one test (`resume`) is not met by them.

**D-53. The checker's phase 0 is a card of its own, `d2c`**, whose one test is
`tests/test_team_chat_check.py` and whose check also is the slice (`scripts/team_chat_e2e.py
--card f3`), so `--phase 0` fails when the slice does. Phase 0 also runs `vitest list` on each
vitest one test. The pytest file checks the app's one tests by reading their files instead,
because the Python test job installs no `node_modules`.

**D-54. The checker's table entries come in five kinds**, from section 7: a pytest test
(`path::name`), a vitest test (`path::title`), a whole pytest file (`tests/test_kb.py` keeps
passing), a command (`scripts/team_chat_e2e.py --card f3`, passing on exit 0) and the Playwright
journey (`app/e2e/chat.e2e.ts`, read from its JSON report). z1's entry also lists the files z1
deletes (`deleted`), which `--final` requires gone. The checker and its own test name the markers
they look for, so its scans for `NotBuilt(` and markers leave those two files out.

**D-55. Section 7's z1 checks-also are not written yet.** `test_z1_no_stub_and_no_marker_remain`
would fail now and, being in the phase 0 file, fail phase 0; z1 adds it ("z1 adds the final
case", section 3).

## Phase 0 review, round 1

The outcome of each finding of `phase0-review.md`, round 1 (card d2, review fixes, 2026-12-09).
Every finding was checked against the code on this branch and against spec.md before anything
changed. Section 7's checks-also tests that part c did not write (D-55's convention) gain their
new cases in spec.md's section 7, which their card writes; the one tests part c wrote gain theirs
in the test file.

| Finding | Real? | What changed |
|---|---|---|
| Blocking 1: chat rows would be sent by the plan path | Real. `drain_pending` (`shared_reader.py:272`) selects every `waiting` row for the owner with no kind and hands each doc to the plan `_deliver`; the plan path has six owner/doc queries, not two | spec.md 5.5 lists every `plan_outbox` query (`plan_outbox.py` 86, 99, 103, 134, 230, 248; `shared_reader.py:272`; the `db.py:2881` migration, which needs no filter because it runs before `kind` exists) and filters each to `kind='plan'`. `src/brindle/pro/shared_reader.py` is in f3's list (section 3, the checker's table) and in 2 and 3.1. New f3 checks-also `tests/test_plan_outbox.py::test_f3_the_plan_sync_pass_leaves_chat_rows_alone` (section 7, the checker's table) |
| Blocking 2: the `restricted` preset allows more than "never" | Real. `decide` goes deny, then rules, then the subcategory, so a kept caller ask rule came before a group deny, and deploy had no deny | spec.md 5.12: each "never" item is a preset deny rule, settled in the first step; the groups stay `deny` for what a pattern misses; the decision is the stricter of the preset's own and the caller's denies and asks, so a caller's ask never loosens a preset deny. Deploy is named as a list (words `deploy`/`publish`, cluster, infrastructure, image and package release commands, the cloud CLIs); a deploy the list misses asks once only. a3's parametrized test (section 7) gains a merge, an install and a fetch under a kept ask rule, a listed and an unlisted deploy, and another MCP tool. Contract change R5 asks server.md's Settle 6 to point to the list |
| Blocking 3: an accepted work request's text could become the owner's instruction | Real. `launch` passes `prompt` to `agents.spawn` with `person_prompt=True`, so a prompt there is the person's first message | spec.md 5.12 ("What the session is told"), 5.18 and 5.19: the session starts with `prompt=None`; its first input is brindle's own template naming the request, branch and repository; the request's title and text follow as the 5.11 notice from `remote:agent:<name>`; no goal is set from it. a3's one test asserts all four (`tests/test_work_requests.py`). The same test now reads the preset from the permission store and the act from outbox kind `request`, as 5.12 and 5.5 say, in place of a `settings` row and kind `act` |
| Blocking 4: a reuse claim is wrong and the feature already exists | Real. `share_access.py` has no access request; `request_access` (`shared_reader.py:353`, `POST /v1/shared-designs/{doc_id}/access-requests`) and the `access_requested` Inbox row exist; `chat_access_request` is not a server kind | Dropped: `POST /v1/chat/library/{doc}/access-request` (spec.md 5.6 and the `routes_chat.py` stub), the `chat_access_request` kind (5.9), `LibraryRows.tsx` (5.8, the stub deleted). LibraryCard calls the existing route with role `comment`; the Library takes no reason, so `LibraryCard.onAsk()` takes none (5.8, the stub). l2's list loses `LibraryRows.tsx`, `share_access.py` and `InboxQueue.tsx` (l2 has no Inbox row left); 3.1's `InboxQueue.tsx` row reads c1 → c2 → a3; 6.5 drops "with a reason" |
| Non-blocking 1: `store.ts` is not in c2's list | Real. c2 adds `chat_read` and `chat_me` to `Action` | `app/src/store/store.ts` added to c2's list (section 3, the checker's table) and a 3.1 row, c1 → c2 |
| Non-blocking 2: `Card` is already an article with a footer; Take it is merged | Real. `LibraryBoard.tsx` `Card` is an `<article>` with `footer`; `PlanOwnership.tsx` has `takePlan` | Section 2 l2 and 3.1: l2 puts Ask a teammate in the existing footer. UC-50 and UC-52 say Take it is already in the app, covered by plan ownership's tests, and z1 reports no difference |
| Non-blocking 3: `_credit` is mischaracterised | Real. `_credit` credits a worker's report only | spec.md 5.11 cites `msg.sender_id == PERSON_SENDER` in `take_turn_input` |
| Non-blocking 4: more local routes wait on the server than three | Real | 5.6 marks every waiting route **waits**; 5.1 and 6.12 say each waits on one call in a worker thread under `auth.TIMEOUT` and 6.12 lists them by card. `act` waits on its outbox row's delivery pass, so 5.2's "through the outbox" still holds |
| Non-blocking 5: members, read, edit and delete lack server fields; `ChatSendDTO.library` | Real | 5.6: add-member body `{"add": [Who], "notify_seq"?}`, remove by `/members/{sub}` (the stub route too), `read` takes `root`, edit takes `root` and delete `?root=`, links take `if_version` (as `ChatApi.set_links` already does); `ChatSendDTO.library` is one doc id. The `ChatApi` stubs already carried these fields |
| Non-blocking 6: missing error codes | Real | 5.1 adds `preset_required`, `answer_path_reserved`, `device_required` |
| Non-blocking 7: r2 saves order "through `analysis_docs.py`" | Real. 5.2 makes `ChatApi` the one place a chat path is written | Section 2 r2 says `ChatApi.put_order`; `src/brindle/pro/analysis_docs.py` leaves r2's list (section 3, the checker's table) |
| Non-blocking 8: "Files another session holds: none" | Real. Pull request 640 is open and changes many of the listed files | 3.1 names every file of the lists that pull request 640 changes (checked with `gh pr diff 640 --name-only`) |
| Non-blocking 9: a reason form exists | Real. `PlanOwnership.tsx` has the admin-release reason input | `ReasonForm.tsx` is extracted from it (section 2, 5.8, the stub's comment); `PlanOwnership.tsx` joins l2's list (section 3, the checker's table) |
| Non-blocking 10: the preset copy and write-back go beyond the plan | Real: the plan asks for a preset only the owner changes, not a second record | `chat_sessions.preset` dropped (5.4); a missing store entry stops the session, sends `fail` and tells the owner (5.12, 5.18). The `session_log.restore_preset` stub becomes `stop_without_preset`; a3's checks-also is `test_a3_a_missing_preset_entry_stops_the_session` (section 7, the checker's table) |
| Non-blocking 11: public repository | Real, low risk, optional. No server security internals were in spec.md or decisions.md | preflight.md no longer names the server's AWS services |

Contract change requested of server.md in this round: R5 (spec.md, top), sent to the supervisor.

## Card c1, first half (the daemon's routes and the store slice, 2026-12-09)

Building c1 against the merged server (f1, f2, s1, l1) found four places where spec.md section 5
differed from the server. Each went to the supervisor; these are the decisions, and spec.md
5.2 and 5.4 to 5.7 now say them.

**D-56. Replies are filled when a thread is opened.** The server keeps a thread's replies in a
log of their own, and a channel's log holds only a `thread` pointer; opening a channel reads no
replies. The server stays as it is. The cache records the root's reply count and
`last_reply_at` from each pointer, so a channel shows "N replies" from the cache;
`GET /v1/chat/conversations/{conv}/threads/{root}` asks the server for what is past the newest
cached reply (`ChatApi.thread`), caches it, and answers from the cache, marked `stale` when the
server cannot be asked. Replies are rows of `chat_messages` keyed by a new `thread` column (0
for the channel's own log, else the root's seq, with `seq` the `thread_seq`), so a reply never
collides with a channel seq; one migration. Search finds only replies synced this way. c1's test
syncs a pointer and then opens the thread; the app's slice drops a thread's page that arrives
after the person moved to another thread. Rejected: replies in the channel log, which is not
how the server stores them.

**D-57. The pending row and the arrived message share the key the server echoes.** The server
now echoes a message's `client_id` to its sender only (server repository, `brindle/session-4`).
A pending row is dropped when a cached message from this person carries its key, and also when
the send or send-again reply returns its seq (the row is then `sent`), which stays right for a
server without the echo. Rejected: matching on text and time, which fails on a repeated message.

**D-58. An edit is read again from the server.** An `edit` event names its target and carries no
text. The chat link re-reads the target (`ChatApi.around(conv, seq, 0)`) and the cache takes the
new text and `edited_at` (`chat_link.py`, one test in `tests/test_chat_link.py`).

**D-59. A conversation change names the version the app was showing.** The server's conversation
changes (`PATCH …/conversations/{conv}`, `PUT …/links`) need `if_version`, and only a `Conv`
(the create, change and links replies, and `GET …/conversations/{conv}`) carries `version`; a
`ConvRow` has none. No server change: the daemon keeps the version of each `Conv` it is answered
on the cached row (kept across bootstraps) and gives it to the app as `ChatConvDTO.version`. The
app sends the `if_version` it was showing whenever it knows one; only without one does the daemon
read the current version first (`ChatApi.conversation`, new). A 409 `conflict` goes back to the
app with the conversation as it is now, and is never retried. Rejected: the daemon always reading
the version itself, which would make every change win over one the person never saw.

**D-60. The app names a person or a team.** server.md's `Who` has the kinds team, role, person
and author. The local routes accept person and team; the server's other kinds are passed through
where it sends them and shown generically, never breaking a list.


## Card c2 (the Inbox, unread marks, notifications; 2026-12-10)

**D-61. A mention in a muted conversation still notifies.** UC-60 says a muted channel shows nothing
"but a direct mention or something waiting on the person"; c2 reads that the same way for the system
notification (`queue.chatNotifies`): what a mute leaves in the Inbox notifies, unless the level is
"nothing" or a pause holds it. Rejected: a mute silencing even a mention, which would let a muted
channel hide the one thing addressed to the person.

**D-62. Reading a conversation does not read its Inbox rows.** The server keeps the two apart:
`mark_read` moves the conversation's marker and clears its `mentions`, and an Inbox row is read only
through `POST /v1/inbox/read` (opening it from the Inbox, Done, Mark all read). c2 follows the server,
so the sidebar's mark clears on reading while the Inbox row stays until the person deals with it.

**D-63. The read marker waits for the app to be in front.** `useReadMarker` (`ChannelView.tsx`) sends
only while the document is visible and has the focus, at most once a second, and never back; a channel
opened at a message that is already its last is read too (`MessageList`). Rejected: visibility alone,
which is "visible" for a window behind another app on macOS.

**D-64. The mention picker lives in the shared composer.** `useChatMentions` (`Mentions.tsx`) adds the
list above the box when a screen passes `people`; only a channel or direct conversation does, so the
session chat is unchanged. It needed four lines in `Composer.tsx`, which is not in c2's list.

**D-65. A mention reaches the device as person events.** On a mention the server appends an `inbox`
person event and a `read` event carrying the new `mentions` at the same marker (server fix
`team-chat/fix-mention-person-events`, the supervisor's decision after c2 found neither was sent).
The daemon applies a `read` event whose count changed at the same marker (`chat_cache.set_read`) and,
on `inbox`, reads the Inbox feed at once (`inbox_team.poll`) instead of waiting for the 30-second poll.
Rejected: the daemon counting fetched messages that mention the person, which would be a second rule
beside the server's.

## Card b2 (Slack in the app; 2026-12-10)

**D-66. b2: the Slack connection read (the supervisor's decision).** b2 found three gaps against the
server at session-4: no read of the organization's Slack connection, no name for a linked Slack user's
message, and no event when a channel is linked. Without them the card can't say whether Slack is
connected, a message can't show "under the person's name" (UC-63), and other devices miss the mark. The
supervisor sent all three to the server (`team-chat/b1-slack-gaps`), with a fake Slack workspace in its
local backend for J5. What b2 builds against:
- `GET /orgs/{org}/chat/slack`, readable by any member: `{"connected", "team": {"id", "name"},
  "connected_by", "connected_at", "user_linked"}`. The daemon serves it as `GET /v1/chat/slack`
  (`ChatSlackDTO`; spec.md 5.6).
- A `ConvRow` and a `Conv` carry `slack_channel: {"id", "name"}` beside `slack`. `PUT` and `DELETE …/slack`
  answer `{"conversation": Conv}`, as every other change to a conversation does.
- Linking and unlinking append the `conv` event (`changed: ["slack"]`). On any `conv` event the link
  reads the conversation again (`ChatApi.conversation`) and keeps it on the cached row
  (`chat_cache.keep_conv`, which a rename also uses). That adds `chat_cache.py` to b2's list: it alone
  writes the cache's tables.
- A Slack message's `by` carries the member's `name` and `handle` when the Slack user is linked.

**D-67. The Slack mark is the header's own, not a slot.** `ChannelHeader` shows it from `conv.slack`, so
every channel header has it without `ChannelView.tsx` (not in b2's list) passing anything. Linking and
unlinking happen in Settings › Integrations (the Slack card), as section 2 says; the mark's pop-up
points there.

**D-68. The Slack card shows only while Team chat and the `slack` setting are on.** Connecting, the
channel links and disconnecting are an admin's. Linking one's own Slack user is anyone's, so a member
sees the Slack card alone in Integrations. Connecting and linking a Slack user are Slack's sign-ins in
the browser, so the card offers "Check again" instead of polling. A channel is linked by the Slack
channel's id (`C0123ABCD`), which is what the server takes. Rejected: a name typed as in the mock-up
(`#eng-billing`), which the server can't resolve without a Slack call on the request thread.

## Card s2 (supervisors in chat, daemon; 2026-12-10)

**D-69. brindle proposes the tag, and the branch is never empty.** The server's status requires a tag
and a branch, and does not choose a tag itself. brindle sends the person's typed tag, else a slug of
the branch's last part (the repository's name without a branch, `s-<id>` when neither gives one); on
`409 tag_taken` it resends once with the server's `suggest`, and no more. Without a branch, `branch`
carries the repository's name. The supervisor's decision; spec.md 5.11 now says so.

**D-70. `offered` reads one row the uploader keeps current.** `session_log.offered` is called from the
MCP tool list, the native tool list and the permission publisher, each of which must stay cheap. It
reads `chat_sessions` (a row, not private, an org and a channel, the channel still cached and the
person known); the uploader's pass (`_context`, every 10 seconds) makes the full check (scratch, an
address, a linked channel, started while chat was off) and writes or clears the row. Anything it cannot
tell is "not offered". "Started while chat was off": the session started before the time the person's
first bootstrap was saved (`on_since`, kept on the person row).

**D-71. A log batch's `first` is set when it is sent.** The outbox row holds the events; `send_row`
sets `first` from `chat_sessions.uploaded_seq` and stores the server's `head` back. A batch refused or
discarded therefore leaves no gap the server would refuse every later batch for.

**D-72. The verbs reach the daemon under `/v1/holds/chat/{verb}`.** An agent may call only the holds
routes over the daemon's socket (`daemon/auth.py`, not in s2's files), and that prefix already checks the
caller by its process ancestry (`peer.caller_agents`). The route runs `chat_verbs.run`, which answers only
an offered session's lead. A native lead calls `chat_verbs.run` in its own process, through the same
function.

**D-73. Only hook holds are published.** A permission request reaches the chat log from `Holder.register`
(`about`: the tool and the question, never the input), which every hook path uses. A native lead's own
asks (`native/asks.py`, not in s2's files) are not published yet. The hold stays the only authority;
publishing is information and its failure changes nothing.

**D-74. Work-request actions wait for a3.** `team_request_status` with an action queues it in the outbox
(tail `/act/<id>`); `ChatApi.act` and `ChatApi.request` are card a3's, so until a3 the row stays waiting
and the status read says it cannot be read.

**D-75. Private drops what was waiting.** `PUT …/private` with true drops the session's waiting outbox
rows (status, log, permission events), queues `finish` only if a status was ever sent, and then deletes
the uploaded log. The private switch lives in `chat_sessions.private`, not in `sessions.py`, which needs
no change.

**D-76. A teammate's message is framed in its body.** The remote sender id carries kind, handle and tag;
the channel and the message id ride on a first line of the body (`[team chat #<channel> chat:<id>]`,
`wake.remote_body`), which the notice, the CLI frame and the drawn view read back (`wake.remote_parts`).
No new column. The browser panel's send (`web/chat.py`) already sends as the person and needed no change.

**D-77. Chat spend's kind is on the wire; its emitter is not built.** `team_events.KINDS` gains `chat`,
which the server already accepts as its own spend line. Telling which turn a teammate's message caused,
and pricing that turn, needs `events.py` and the native runner's turn accounting, outside s2's files; it
is left for a later card.

## Card a3 (outside agents, work requests, the restricted preset; 2026-12-10)

**D-78. The first message of a session started from a work request is brindle's: `sender_id is None`.**
spec.md 5.12 and a3's test said the same thing in two ways ("its first message is brindle's" and
"`sender_id is None`"). The code follows what the server does for brindle's own acts (the server marks
them `by.kind` "brindle"), and the local session shows a message with no sender as brindle
(`supervisor._sender`): the kickoff is queued with `sender_id=None`, never `PERSON_SENDER`, and the
test asserts `sender_id is None`. 5.12 now says both, in one sentence. Rejected: a literal sender
`brindle`, which no reader of the queue knows and which would read as a remote sender.

**D-79. The restricted preset never deploys a known deploy command; an unknown command asks once
(Decision 82, the person's, in pawdelta-web's decisions.md).** A command on 5.12's deploy list is
refused whatever is answered: even a saved allow of that exact call does not reach it. A command the
list does not recognise is unmatched, so it asks the owner once, with no saved Allow. spec.md 5.12 and
section 7's a3 row say exactly that, and `test_a3_the_restricted_preset_decides_as_its_table_says`
has one row for each (`kubectl apply` denied, `ansible-playbook` asks).

**D-80. The never list is a check in code, run first.** `permissions.restricted_never` refuses push,
merge, the network Git verbs, the deploy list, installs, network programs, fetches, other MCP tools and
paths outside the worktree before any rule, group or caller rule is read. 5.12 called these "preset deny
rules"; a matcher per item would miss forms (`python -m pip install`, `rsync host:`) that a check reads
directly. The preset's rules still deny env and secret files, and its groups still deny what the check
does not name.

**D-81. A restricted session is enforced even with the permission policy off.** The PreToolUse hook,
its matcher and `permission_request_decision` ran only where the repository's `permission_policy` is
on, so a repository with it off would have run the session with no preset at all. They now run for a
session with a preset entry (`agents.under_session_preset`), and a lookup that fails counts as
restricted. This touched `agents.py` and `providers.py`, outside a3's list.

**D-82. The preset entry is written from `agents.spawn`'s `on_row`.** `sessions.start` gains `preset`
and `write_files`; `spawn` calls `on_row` once the root's row exists and before goals are read or
anything launches, and marks the row failed if it raises. A session started with a preset reads no
`goals.md` kickoff (`claim_goals=False`), so nothing in the worktree becomes its first prompt.

**D-83. The request a session took is an agent mark.** spec.md 5.12 keeps the request in s2's
`chat_sessions` row. a3 was built before s2 merged, so it records the request as a `chat-request` mark
on the root (request, conversation, org, preset); `session_for_request` and `stop_without_preset` read
it. s2's status pass is what is to call `stop_without_preset` and send `request` and `preset` in the
status body; joining the two is left for a follow-up.

**Reported to the supervisor (server differs from the spec):** the server's `Request.from` names an
agent by its id alone, and listing agents needs an org admin, so the session's remote sender is
`remote:agent:<agent id>`, not the agent's name; and a request failed for a missing preset is settled
`failed` on the server, so "accept it again" (5.12) is impossible: the sender has to send a new one.

## Card l2 (files and the Library in chat; 2026-12-11)

**D-84. The Library card's route answers one item per document.** The server's
`GET /orgs/{org}/chat/library/{doc}/links` gives back-links (conv, name, seq, root, at, by), while
`ChatLibraryLinkDTO` is (doc, title, kind, stage, access). The daemon returns one DTO for the document.
Title and kind come from the linking message's snapshot (`Message.library`), overlaid by the Library's
own answer when the person may read it. `access` comes from that read: a 403 or 404 means false.
`stage` is the board's `stageOf`, computed from the document's design view (`_stage` in
routes_chat.py), and is left empty when access is false. (Supervisor's decision.)

**D-85. A member's supervisor proposes Library items through brindle's local paths.** The server's
propose route is for outside agents only. So `team_propose` with `area=library` for a member's session
works locally:
- a decision goes to `knowledge.propose_decision`, until someone records it;
- a document or backlog item is written to the branch's docs folder, and reaches the Library when the
  branch merges.

(Supervisor's decision.)

**D-86. "Allow always" on a supervisor's attachment saves brindle's exact rule.** It works as the
Inbox's allow-always does: `permissions.add_rule(*learnable_pattern(req), "allow")` for
`other chat/attach-file:<conv>:<name>`, written only after the owner allowed it. A later attachment of
that file to that channel is settled by that rule, with no ask. A saved action
(`permission_grants.settle`) also settles it. Any other allow, such as the preset's or a group's, still
asks, because 5.16 lets only a saved Allow post unasked.

**D-87. The outbox row's key goes on uploads and on the Library create.** `deliver_chat` puts each row's
`client_id` in the body as `idempotency_key`. `ChatApi.upload_file` sends it in the upload's query, and
`share_decision` sends it in `POST /analysis-docs`. The server answers a repeat with the first file or
document (pawdelta-web `team-chat/l1-upload-idempotency`), and the driver resends one upload to see
this.

**D-88. Ask a teammate is a work request about the plan.** UC-48 asks for "the message only". The
board's footer sends it through `POST /v1/chat/conversations/{conv}/ask-teammate`, which writes a
`request` row to the outbox: server.md's `CreateRequest` with `about.plan`, to one member, in a channel
or direct conversation the person picks. The answer, Accept or Reject with a reason, comes back on a3's
request card. The offer appears only on an approved, shared plan (`asksTeammate` in libraryStages.ts).

**D-89. Files outside l2's list.**
- `permission_grants.py` gains the `chat/attach-file` grouping. Without it, `team_policy` refuses an
  org control over it, and the whole policy becomes unreadable.
- `chat_cache.py` gains `keep_file`, `cached_file` and `file_message`, because that module alone writes
  `chat_files`.
- `native/tools.py` and `org_permissions.py` needed no change: the tool's schema comes from
  `chat_verbs`, and org controls validate through `ORG_GROUPINGS`.

**D-90. The driver gives the local server a files folder.** `brindle_local_backend.py` sets neither
`BRINDLE_CHAT_FILES_BUCKET` nor `BRINDLE_CHAT_FILES_DIR`, so every chat file route answered 503. The
outbox held the upload, and the message behind it, as waiting. `blob_store.chat_files_from_env` reads
`BRINDLE_CHAT_FILES_DIR` for local runs, so `team_chat_e2e.Server` sets it to a folder of the run.

**Reported to the supervisor (server differs from the spec):**
- the Library-links shape (D-84);
- members cannot propose to the Library (D-85);
- uploads and the Library create had no idempotency key (since fixed, D-87);
- the local backend has no files folder (D-90).

## The chat screens' coverage (UC-10, 11, 12, 35, 38, 70, 83; 2026-12-11)

**D-91. Adding a person to a direct conversation starts a group conversation.** The server fixes a
direct conversation's people: adding to one answers 422 "a direct conversation has a fixed set of
people", and creating one for a set of people that already has one returns it. So, in a direct
conversation, Members offers people only. Its button, "Start a group", creates the direct conversation
of everyone already in it plus the people added, then opens it; the first conversation is unchanged.
Before this, the app called the members route, which the server refuses. (Supervisor's decision.)

**D-92. A conversation is cached as soon as its creator's daemon creates it.** The create reply carries
the server's `Conv`, so `chat_cache.keep_created` writes it to the cache at once. The creator's first
send or links call then works without waiting for the server's member event, which used to be refused
`not_a_member` for a moment. The event's refresh then replaces the row with the bootstrap's.
(Supervisor's decision.)

**D-93. One suggested channel per root Git address (UC-70).** `GET /v1/chat/repos` gives each local
checkout's address, by the server's own rule (`chat_cache.repo_address`, as `normalise_repo` does). The
sidebar suggests the first address that no channel links and that was not turned down, however many
checkouts share it. A checkout with no remote is not suggested, since a channel could not link it.
"Not now" is remembered per address. The sidebar asks this route only while chat is on, so the project
list (`GET /v1/repos`) runs no git. Spec 5.8's `SuggestedChannel` props change to match.
(Supervisor's decision.)

**D-94. A conversation joined while connected is read once when its subscription is confirmed.** The
link's refresh reads the bootstrap, then subscribes. A message posted between the two reached no socket
here, and the bootstrap's head said there was nothing to fetch. So the first message of a conversation
someone else had just made could stay missing until the next one. Now, when the socket confirms a
subscription that a refresh made while connected, the link reads the events after `have` once
(`ChatLink._since_joined`). The usual catch-up takes any further pages. Subscriptions made at connect
are unchanged, so a connect costs no extra calls. Found once the journey stopped waiting before the
creator's first send (D-92).

**D-95. The Inbox filter is kept per person on the device (UC-83, D-13).** Its key is
`brindle.inbox.filter:<sub>` for the signed-in person. With nobody signed in to chat, the device-wide key
is used as before.

**D-96. The picker lists the organization's teams (UC-12).** The server's people route gave people and
sessions only, and `/orgs/{org}/teams` needs the budgets permission, so a chat member could not find a team
to add. The server's people route now also returns `teams` (id, name, member count; pawdelta-web
`team-chat/fix-chat-teams-list`). `GET /v1/chat/people` passes each on as a `ChatPrincipalDTO` of kind
`team`: `sub` is the team's id, and the new field `size` is its people. The picker shows a team with its
size in Members and in the create form, but never for a direct conversation. (Reported to the
supervisor; the server fix was the supervisor's decision.)

## The notification level decides notifications only (person's decision, 2026-12-12)

F-threads-attachments-3 found that spec.md disagreed with UC-14 and the mock about the Inbox. spec.md said the person's level drops Inbox rows. UC-14 and the mock show "Threads you follow" in the Inbox at the default level. The person decided that the level applies to notifications only, and that the mock is followed exactly. So the Inbox lists every row whatever the level, and the level only chooses what raises a notification. Wherever spec.md and the mock disagree on a screen, the mock wins.
