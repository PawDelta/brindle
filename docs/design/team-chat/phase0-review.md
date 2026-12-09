# Team chat: independent review of Phase 0 (brindle)

Run by the supervisor on 2026-12-09 as the gate after d2, by a reviewer that did not write
`spec.md`. The outcome of each finding is logged in `decisions.md`.

## Round 1: fail

### Blocking

1. **Chat rows would be sent by the plan path.** Where: spec.md 5.5 "The generalised outbox"
   and the f3 file list in section 3. The spec says that once f3 adds `kind`, "nothing in the
   plan path changes except that its two queries gain AND kind='plan'". That is not true.
   `src/brindle/pro/shared_reader.py:272`, `drain_pending`, selects every `waiting` row in
   `plan_outbox` for the owner, grouped by `doc`, and runs the plan `_deliver` on each one, with
   no kind filter. After f3, chat, session, request, file and decision rows (doc
   `<org>/<conv>`) would go to the plan delivery path. `shared_reader.py` is not in f3's list.
   Fix: add `src/brindle/pro/shared_reader.py` to f3's list, filter it to `kind='plan'`, list
   every `plan_outbox` query (plan_outbox.py lines 86/103/134/230, shared_reader.py:272, the
   db.py:2881 migration), and add a check to f3's outbox test that the plan sync pass leaves
   chat rows alone.
2. **The `restricted` preset allows more than "never".** Where: spec.md 5.12, the "Never" row.
   The server specification says "Never, whatever is answered". Only push and merge get
   explicit deny rules. Install, fetch and other MCP tools are blocked only by capability
   groups (`shell/install`, `network/fetch`, `network/search`, `mcp/other`).
   permission_groups.py:7-8 says the order is "a deny first, then an explicit rule, then the
   subcategory". The spec also keeps the caller's org and repo "ask" rules. So a kept ask rule
   (for example on `npm install` or `curl`) comes before the group's deny, the owner gets
   asked, and "Allow once" lets it run. Deploy has no deny of any kind: it is unmatched, so it
   asks and can be allowed once. Fix: write each "never" item as a preset deny rule (or put the
   preset's group denies ahead of kept ask rules), name what counts as deploy, and add these
   cases to a3's parametrized test.
3. **An accepted work request's text could become the owner's instruction.** Where: spec.md
   5.12 (Accept) and the 5.18 safeguard row "A teammate's or an agent's text steers a
   supervisor". The spec never says how an accepted work request's text reaches the restricted
   session. `service.sessions.start(..., prompt=...)` (service/sessions.py:712) takes a prompt,
   and that becomes the person's own first message. If a3 passes the outside agent's text that
   way, the agent's words become the owner's instruction, which the safeguard says never
   happens. Fix: say the session starts with a brindle-written prompt, the request text is
   delivered as remote data (the 5.11 notice with a `remote:agent:<name>` sender), and
   autopilot or the goal is not set from it. Add this to a3's test.
4. **A reuse claim is wrong and the feature already exists.** Where: section 2 l2 ("Ask for
   access"), section 5.6 (`POST /v1/chat/library/{doc}/access-request`), section 5.9
   (`chat_access_request`) and `LibraryRows.tsx`. `src/brindle/pro/share_access.py` has no
   access request. The existing one is `request_access` in
   `src/brindle/pro/shared_reader.py:353`, served at
   `POST /v1/shared-designs/{doc_id}/access-requests` (routes_visuals.py:1584-1586). The Inbox
   kind `access_requested` already exists too (inbox_team.py:37,47;
   InboxQueue.tsx:116,212,696). The server's Inbox table has no access-request kind, so
   `chat_access_request` also breaks the contract. Fix: LibraryCard calls the existing route
   (adding a reason only if the Library takes one), the existing `access_requested` row is
   reused, and the new route, the new kind and `LibraryRows.tsx` are dropped.

### Non-blocking

1. spec.md 5.7 vs section 3: c2 adds the `chat_read` and `chat_me` actions to `Action` in
   `app/src/store/store.ts` (store.ts:89), but `store.ts` is not in c2's list and has no entry
   in 3.1. Fix: add it with the order c1 then c2.
2. Section 2 l2, 3.1 `LibraryBoard.tsx`, UC-50: on this branch `Card` is already an
   `<article>` with a `footer` prop (LibraryBoard.tsx:78-87). Plan ownership, including Take
   it, is already merged (PlanOwnership.tsx `takePlan`, inbox_team.py `OWNERSHIP`). Fix:
   restate l2's change; UC-50 and z1 should not report Take it as a difference from the
   mock-up.
3. spec.md 5.11: the spec says "`_credit` gives it no credit as an instruction". `_credit`
   (supervisor.py:197) only credits a worker's report. Being the person is decided by
   `msg.sender_id == PERSON_SENDER` in `take_turn_input`. Fix: cite the right check.
4. Sections 5.1 and 6.12 say only three local routes wait on the server. 5.6 has many more
   that do: people, work, log read, members, links, order, decide, requests, agents, Slack,
   file fetch. Fix: list them all, each under `auth.TIMEOUT` in a thread.
5. 5.6 members route: the body `{"who"}` cannot carry the server's `notify_seq`, which UC-22
   needs. `read` lacks `root` and edit/delete lack `root` for thread replies.
   `ChatSendDTO.library` is a single doc id on the server, not a list. Fix: align these fields.
6. 5.1 error list: the server's codes `preset_required`, `answer_path_reserved` and
   `device_required` are missing.
7. Section 2 r2 says board order is saved "through `analysis_docs.py`", but 5.2 says `ChatApi`
   is the only place a chat route path is written. Fix: drop `analysis_docs.py` from r2.
8. Section 3.1 says "Files another session holds: none". decisions.md D-44 says pull request
   640 (open) holds `pyproject.toml` and `libraryStages.test.ts`. Fix: name them.
9. Section 2 l2 says "no reason form exists". PlanOwnership.tsx:303-426 has an inline reason
   input; extract it, not a new one.
10. The `chat_sessions.preset` copy and the write-back loop in session_log.py go beyond the
    plan. A missing store entry could simply refuse or stop the session instead.
11. Public repository: no server security internals are copied into spec.md or decisions.md.
    preflight.md:17 names the server's AWS services; low risk, optional to trim. No "preview
    until a review passes" wording remains.

### Confirmed by the reviewer

- Reuse claims: all 113 existing paths named outside "(new)" lines exist on this branch. About
  196 symbol checks were run; every named symbol exists. Claims that fail: share_access.py has
  no access request (blocking 4); LibraryBoard `Card` is already an article with a footer
  (non-blocking 2); `_credit` is mischaracterised (non-blocking 3).
- 6.1 to 6.11 give each of the 11 items its own heading. All 10 brindle cards have an exact
  file list and a named failing test. Of 26 files shared by two or more cards, all 26 have an
  order in 3.1; `store.ts` is missing from both. All 25 "What to try" rows and all 9 "Not
  drawn" items map to use cases that name a real mock-up screen.

The supervisor spot-checked blocking 1 and 4 against the code before assigning the fixes; both
are as described.
