# Team chat: decision log (brindle half)

Each decision taken alone while building, as the process asks: the question, what was chosen,
the alternative rejected, and why. Where the mock-up and the plan disagree, the plan wins and the
difference is recorded here (marked **Mock-up vs plan**). The pawdelta-web half keeps its own
log beside `server.md`.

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
