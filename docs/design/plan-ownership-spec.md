# Plan ownership: specification (brindle and app)

Task w1 of the approved plan "Plan ownership: take an approved plan from the board" (revision 10). The plan is the source of truth for behaviour; this document fixes the contracts, data and tables against the code as it is on 2026-12-07. Where the plan and the code disagree on a fact, the code wins and the row says so (**corrects the plan**). The server half (the seven server routes, `owner_of`, the 49 `created_by` uses, deletion, the real-database test run) is specified in pawdelta-web, `docs/specs/plan-ownership-server.md` on `design/plan-ownership-server-spec`. The two specifications hold one contract: the server contracts below are the ones brindle sends and reads, reconciled with the server spec's section 10 (section 9 here lists what changed and the two behaviours left for the person).

Mock: [plan-ownership-mock.html](plan-ownership-mock.html), the version the person approved, byte for byte. Contract fixtures: `tests/fixtures/plan_ownership/` (server hop) and `tests/fixtures/plan_ownership/local/` (daemon to app), one file per message, `<route>.<request|reply|refusal code>.json`, and `common.<code>.json` for the refusals every route shares. The server hop's files are pawdelta-web's own copies: `tests/test_plan_ownership_contract.py` compares them, after JSON normalisation, with a pawdelta-web checkout named by `PAWDELTA_WEB` (at `PAWDELTA_WEB_REF`, a branch or commit, when set), and skips that comparison when none is named.

## 1. Reuse map

`file:line` is where the reused piece starts. "New" says why nothing existing serves.

### brindle

| Need | Reuse | New |
|---|---|---|
| Call the server about a shared plan | `review_policies.ask` `src/brindle/pro/review_policies.py:197` (records org-rule refusals); `analysis_docs._call` `src/brindle/pro/analysis_docs.py:406` for a document with no local plan | None |
| Read a refusal's status, code, text | `analysis_docs.Refused` `analysis_docs.py:448` (`status`, `code`, `reason`) | `plan_ownership.refusal`: keeps the extra fields (`holder`, `since`, `rev`, `fields`) that `Refused` drops |
| The plan's repository on the server | the server already accepts `repo_key` on every create (pawdelta-web `analysis_docs.CreateRequest`, designs included) and returns it in the detail; `orgkey` computes it (`analysis_docs.py:250` sends it for uploads) | `_post_new` sends it (F2); `sync_owner` sends it once for a share made before |
| Daemon errors to the app | `ServiceError(code, message, status, **extra)` `src/brindle/service/errors.py:28`, `to_json` puts extra beside code and message | None |
| Replies to the app, app types | `_DTO` `src/brindle/service/dto.py:15`; exported by `daemon/schema.py`; `npm run gen:api` to `app/src/api/schema.ts` | `PlanOwnershipDTO` and seven nested DTOs; `PlanOwnershipReplyDTO`. They keep `_DTO`'s `extra="ignore"`: the server deploys first and may add fields to the block |
| Keep machines in step | `shared_docs._remember` `src/brindle/pro/shared_docs.py:459` writes `plan_shares.review` (keys in `REVIEW` `shared_docs.py:112`); `shared_docs.sync` `:2325` | Keys `owner`, `assigned`, `build` in that JSON; `apply_ownership` called from `_remember` |
| Background sync of plans | `shared_docs.sync_open` `:2701` | Its query (states `open`, `redirected`) gains approved plans this account owns or builds (finding F3); its pass also reads each `taken` copy's ownership (`refresh_taken`) and resumes a Build from the board that stopped (`resume_imports`) |
| Text of a Library revision as a local revision | `shared_docs._readable` `:1573`; `plan_docs.insert_revision` `src/brindle/plan_docs.py:314` | Source value `import` |
| Plan row for a plan that did not start here | `shared_docs._import` `:1618` only adds a revision to an existing `open` plan | `import_plan`: the row, its revision, its `plan_shares` row and votes in one transaction |
| Build from the app, work released after the reply | `_PersonPlanAction` `src/brindle/daemon/routes_visuals.py:430`; `plans.build` `src/brindle/plans.py:2329` | Board Build route through the same class; the claim call inside `plans.build` for a shared plan |
| Start the split's tasks | `plans._dispatch_approved_tasks` `plans.py:1842`; linked `assign` (`plan_worker`) | None |
| A session for the builder | `agents.spawn` `src/brindle/agents.py:647`, as `sessions.handover_to` `src/brindle/sessions.py:172` calls it | None |
| Tasks of a lost copy wait for the supervisor | `plans._hold_for_supervisor` `plans.py:1924`; `plan_cancel_holds` `src/brindle/db.py:1648` | None |
| States to publish | `plans._board` `plans.py:838` and `_task_state` `plans.py:761`: queued, working, in review, merged, cancelled | None |
| Design detail to the app | `routes_read.analysis_doc` `src/brindle/daemon/routes_read.py:1599` proxies the server's detail unchanged (`:1613`), so `design.ownership` reaches the app with no daemon change | None |

### App

| Need | Reuse | New |
|---|---|---|
| Type on the detail | `AnalysisDocDetail.design` `app/src/api/client.ts:1037`; `DesignRecord` `app/src/screens/Library/libraryStages.ts:17`, filled by `loadRecords` `:150` | `design.ownership?: PlanOwnershipDTO \| null` (added by w1) |
| Calls | Typed methods on `DaemonClient`, like `buildPlanVersion` `client.ts:2516` | Five methods (section 4) |
| Refresh after an action | `libraryChanged` `app/src/store/libraryReader.ts:50` | None |
| A refusal on the card | `DaemonError.code` `app/src/api/errors.ts`; inline `role="status"` line as `LibraryList.tsx:359` | Read `holder` from the error body (one optional field on `DaemonError`) |
| Faces, progress, time | `Face` `app/src/screens/Library/parts.tsx:84`; `TaskBar` `LibraryBoard.tsx:17`; `taskProgress` `libraryStages.ts:208`; `changedAgo` `libraryStages.ts:446` | `taskProgress` reads `ownership.build` counts when the plan has no local tasks |
| Teammate picker | `client.designPeople` `client.ts:2681` (`/v1/library/designs/{id}/people`: by Library document, so it works with no local plan; `planPeople` `client.ts:2591` needs a plan id) | A small picker |
| Reason before an admin release | `Override` `app/src/screens/Session/Visuals/DocPolicies.tsx:53`; `Sheet` `app/src/components/Sheet.tsx:36` | A small form |
| Columns | `stageOf` `libraryStages.ts:122` | First two rules |
| The card | `Card` `LibraryBoard.tsx:68` (one `<button>`) | Container: the button plus a footer (another worker is moving the footer now: `refactor/library-card-footer`) |
| Tests | `library()` fake client `app/src/screens/Library/LibraryView.test.tsx:30` | Rows |

## 2. Route contracts

### 2.1 Server (pawdelta-web), as brindle sends and reads them

Prefix `/analysis-docs/{doc_id}/design/ownership`. Bearer sign-in as every Library call. Every 200 reply is `{"ownership": <block>}` (section 3.1). Refusals: `{"error": code, "error_description": text, ...extra}`; a body that fails the server's request model is `{"error": "invalid_request", "fields": [...]}` with no text. Times are the server's whole seconds (ints); brindle echoes them unchanged (`claim` is `build.at` as received: a float is refused 422).

| Route | Request body | 200 | Refusals (status `error` extra), beyond the common ones |
|---|---|---|---|
| `POST …/take` | `{}` | block, caller owner | 403 `forbidden`; 409 `taken` `holder`,`since`; 409 `claimed` `holder`,`since`; 409 `shipped`; 409 `not_approved`; 409 `awaiting_owner_sync` `holder` |
| `POST …/assign` | `{to: account id, note?, done?, branches?}` (the last three as release, when the owner gives up a started build) | block, `to` owner, `assigned.by` caller | 403 `forbidden`; 404 `not_found` (assignee cannot read the plan or is not in its people org); 409 `task_running`; 409 `shipped`; 409 `not_approved`; 409 `awaiting_owner_sync` `holder`; 422 `invalid_worker` |
| `POST …/build` | `{rev: int}` | block, caller owner, `build.state` `claimed` | 403 `forbidden`; 409 `claimed` `holder`,`since`; 409 `shipped`; 409 `stale` `rev`; 409 `not_a_version` `rev`; 409 `not_approved`; 409 `awaiting_owner_sync` `holder` |
| `POST …/release` | `{note?: str, done?: [worker id], branches?: [{worker, name, pushed}]}` | block, `owner` null, `last_release` filled | 403 `forbidden`; 409 `task_running`; 409 `shipped`; 409 `not_shared`; 409 `not_approved`; 409 `awaiting_owner_sync` `holder`; 422 `invalid_worker` |
| `POST …/admin-release` | `{reason: str}` | block; of an approved plan `owner` null and `last_release.reason` set; of a plan not approved whose owner has left, the admin owns it (section 9) | 403 `forbidden`; 409 `shipped`; 409 `not_approved` (a plan not approved whose owner is still a member of an org it is in); 422 `invalid_request` `fields` (no reason) |
| `PUT …/progress` | `{claim: int, workers: [{id, state}], session?: agent id}` | block | 403 `forbidden` (not `build.by`, or `claim` is not the current `build.at`); 422 `invalid_worker` (an id not in the split of `build.rev`) |
| `POST …/sync` | `{repo_key?: 64 hex}` | block | 403 `forbidden` (not the owner) |

Common refusals, any route (`common.<code>.json`): 401 `invalid_token`; 404 `not_found` (the plan cannot be read, or is not a design: the Library hides a plan's existence, never 403); 422 `invalid_request` `fields`; 409 `conflict` (the record kept changing under the write); 403 `ownership_off` (the server's setting is off: take, assign, release, admin release, and build by anyone but the owner). The server's 403 `switch_off`, 403 `team_plan_required` and 503 `key_unavailable`, which every design write gives, have no fixture and are passed on the same way.

`state` in progress is one of `queued`, `working`, `in review`, `merged`, `cancelled` (`plans._task_state`); `session` is the building supervisor's agent id, never a session name (the progress item is not sealed). Absent optional fields are left out, never sent as null (`plan_ownership.request`). A repeated request whose effect is in place answers 200 and writes nothing (section 5.2).

**Sync** is how the owner's upgraded app says it speaks ownership (section 0 #3 of the server spec): it sets `ownership_v`, which ends `awaiting_owner_sync`, and stores the plan's `repo_key` when the server holds none (a stored key is never replaced). brindle sends it at the owner's first sync of each shared plan, after the approval sign-off a gateless plan needs and the build claim and progress of a plan this machine builds (`sync_owner`, w7), and again only while the share has no `repo_key`.

**Approved, on the server** (server spec 3.3): the judged revision is ready and either the plan has a gate (a required reviewer or a covering org rule) or that revision carries a sign-off by its author or owner. brindle sends that sign-off (the existing `POST /design/sign-offs`) for a shared plan with no gate that the person approved here, after the approval's picks, cast as votes, are sent (F1): before the claim when they Build (`claim_at_build`), and otherwise at the next sync (`at_sync` runs `sync_owner` while one is owed), which also covers a plan approved here before the release.

Choices made where the plan names no code, as both specifications now hold them:

| Where | Plan says | Chosen |
|---|---|---|
| Every 200 | "replies with the ownership block" | `{"ownership": block}`, the shape of the design detail |
| A plan the caller cannot read | not listed | 404 `not_found`, as every Library route |
| Assign, assignee cannot read | "404" | code `not_found` |
| Admin release without reason | "422" | `invalid_request` with `fields`, the server's one validation format |
| Build of a plan locked by migration | not listed for build | 409 `awaiting_owner_sync` to anyone but the owner, as the migration rule says ("cannot be built by someone else"); release is locked the same way |
| Take, assign, build, release, admin release of a shipped plan | only release lists `shipped` | 409 `shipped` wherever the caller has the right (take and build by others, assign and release by the owner, admin release by an admin) |
| Take of a claimed plan | `taken` | 409 `claimed` `holder`,`since` (who builds it) |
| Build at another revision when someone else holds the claim | not listed | 409 `claimed`: a claim stands whatever the revision; `stale` / `not_a_version` only while there is no build |
| Release of a plan that is not approved | not listed | 409 `not_approved` |
| Release of a plan only its owner can see | not listed | 409 `not_shared` |
| Release or admin release of an unassigned plan by someone who did not release it | the repeat rule names only the releaser | 403 (no widening of the repeat to other callers) |
| Where the repeat check sits | "answers 200 and writes nothing" | before the lock and rights, after the approval check (5.1) |
| `can` | "for this viewer, from the same checks" | true only for a change (✓), with the two exceptions in 5.1 |

### 2.2 Local daemon routes (brindle), for the app

Declared in `daemon/routes_visuals.py` beside the library design routes (`:1408`). Path `/v1/library/designs/{doc_id}/ownership/{action}`, addressed by Library document because the person may have no local plan. Every 200 is `PlanOwnershipReplyDTO`: `{ownership, plan_id, session}`; `plan_id` and `session` are set only by Build. Errors: the daemon's format `{"error": {"code", "message", ...extra}}`; a server refusal keeps its status, code and extra fields (`plan_ownership.refusal`), so `holder` reaches the card.

| Route | App request body | Daemon does | Refusals beyond the server's |
|---|---|---|---|
| `POST …/take` | `{}` | `plan_ownership.take`: server take; `apply_ownership` on the block if a local plan links the document | none |
| `POST …/assign` | `{to, stop_workers?: bool, push?: bool}` | `plan_ownership.assign`: of a build held here, assigned to someone else, gathers `done` and `branches` as `release_build` does (with `stop_workers` and `push` as there) and sends them with `to` | 409 `unpushed` `workers`, as release |
| `POST …/build` | `{rev}` | `plan_ownership.build_from_board` through `_PersonPlanAction`: local checks, server build, `import_plan`, session; work is released only once the reply is written | Before any server write: 409 `not_cloned` (no checkout whose `repo_key` matches the plan's); 409 `conflict` (a live plan written on this machine links the document: its own Build builds it, use case 19); 422 `unreadable` (the approved revision can't be read); 503 `unavailable` (the org key can't be read, so no checkout can be matched) |
| `POST …/release` | `{note?, stop_workers?: bool, push?: bool}` | `plan_ownership.release`: of an unbuilt plan, server release; of a build held here, `release_build` (409 `task_running` while a worker is `working` or `in review`, unless `stop_workers`, which stops them first with their branches kept; gathers `done` and `branches`, F4) | Of a build held here, before any server write: 409 `unpushed` with `workers` (the ids whose merge is only on this machine's session branch) while `push` is absent: the app offers to push the session branch first and sends the release again with `push: true` (pushes it; those workers then count done) or `push: false` (they are recorded unfinished) |
| `POST …/admin-release` | `{reason}` | `plan_ownership.admin_release` | none |

Each local route passes on every server refusal of its route and the common ones (`local/<route>.<code>.json`, `local/common.<code>.json`) through `plan_ownership.refusal`: same status and code, the server's text as the message (`HTTP <status>` when it sent none), and the extra fields `holder`, `since`, `rev`, `fields`. Progress and sync have no local route: only brindle sends them. Signed out (the server's 401 `invalid_token` included): 401 `signed_out`, from the sign-in layer, so `invalid_token` never reaches the app; Library unavailable on the plan: 402 `not_entitled`; offline: as every Library route (`ServiceError` map `service/errors.py:42`). Before the owner's assign or release of a plan still `awaiting_owner_sync`, the daemon runs `sync_owner` first, so a build this machine runs without a claim is claimed before the plan changes hands.

## 3. Data structures

### 3.1 The ownership block (server, read by brindle and the app)

`service.dto.PlanOwnershipDTO`; generated as `PlanOwnershipDTO` in `app/src/api/schema.ts`.

| Field | Type | Meaning |
|---|---|---|
| `author` | `{id, name}` | `created_by`; never changes; `name` null once the account is gone |
| `owner` | `{id, name, member: bool, since: int} \| null` | null = unassigned; `member` false once removed from every org the plan is in (they then have no owner rights); `since` when they became the owner |
| `assigned` | `{by: {id, name}, at: int} \| null` | set by assign; cleared by take, release, admin release, a Build by someone else |
| `build` | `{by, at: int, state: claimed\|building\|shipped, rev, merged, total, last_heard: int \| null, session: agent id \| null} \| null` | `by` is always the owner; counts, `last_heard` and `session` from the progress item whose `claim == build.at`, else 0, 0, null, null |
| `last_release` | `{by, at: int, note, done: [worker id], branches: [{worker, name, pushed}], reason} \| null` | the last build given up; `note` is the releaser's own; `reason` is set only by an admin release (its `note` is null) |
| `awaiting_owner_sync` | bool | approved before the release and not yet synced by its owner's upgraded app (section 2.1, Sync) |
| `can` | `{take, assign, build, release, admin_release}` | for this viewer, from the same checks the routes run (section 5.1); all false while the server's setting is off |

Times are ints (epoch seconds). The DTOs keep `extra="ignore"`, so a field the server adds later is dropped, not refused.

### 3.2 Server record (fixed by the server spec; listed for what brindle relies on)

| Field | Shape | On old records |
|---|---|---|
| `plan_owner` | account id, or the unowned marker `"~unowned"` | absent = `created_by` |
| `plan_owner_at` | int | absent = the record's `created_at` |
| `assigned` | `{by, at}` | absent |
| `build` | `{by, at, state, rev}` | absent |
| `last_release` | as in the block, in the sealed head (text is never on the record) | absent |
| `ownership_v` | 1 | absent |
| progress item | `{claim: int, workers: [{id, state}], session: agent id \| null, at: int}` | none |
| `repo_key` in the sealed payload | HMAC of the repository identity (64 hex) | exists today and is accepted on every create (finding F2, corrected); null on plans brindle shared before it sent one, until the owner's sync stores it |

brindle reads only `owner: null` in the block, never the marker.

### 3.3 Local (brindle)

| What | Type | Written by | Read by | On existing rows |
|---|---|---|---|---|
| Plan state `taken` (`plan_ownership.TAKEN`) | `plans.state` value; `PlanDTO.state` | `apply_ownership` (also through `release_build` and an assign of a build held here): a live copy (`open`, `redirected`, `approved`) whose share's account no longer owns the plan, its queued tasks held for the supervisor (`plan_cancel_holds`); it comes back, in the state it left, once that account owns the plan again | reader (no Build, Approve, revise), `plans.HOLDING` excludes it, so `build`, `start_draft`, `propose` and `cancel` refuse it | none have it |
| `plans.origin` | JSON `{doc_id, rev, author, built_at: build.at (int), from_owner}` (`plan_ownership.Origin`); NULL for a plan written here | `import_plan` | reader byline "written by X, built by you"; a second import finds the plan by `doc_id`, `rev` and owner while it is live and its session open | NULL |
| `plans.decision` of an imported plan | gains `by` (builder's account), `via: "board"` | `import_plan` | history, reader | unchanged |
| `plan_revisions.source` | gains `import` (`plan_ownership.IMPORT`) | `import_plan` | history | unchanged |
| `plan_shares.review` | gains `owner`, `assigned`, `build`, `last_release`, `awaiting_owner_sync` (as in the block; `plan_ownership.OWNERSHIP_KEYS`) | `apply_ownership`; `_remember` keeps them from the design's block, and as they were when an answer carries no block | `release`, `assign`, `publish_progress`, `sync_open`, reader | keys absent = unknown, treated as "owned by the share's owner" |
| `plan_shares` row of an import | `owner` = builder's account, `org_id`, `doc_id`, `remote_rev` = imported rev | `import_plan` | `_own` `shared_docs.py:169` requires owner = this account | n/a |
| `plan_history_events` | lines "built by" (kind `built`), "passed to" (`passed`), "released" (`released`), "back with you" (`returned`); a taken copy's event key is `taken:<since>:<state it left>`, which is the state it comes back to | `import_plan`, `apply_ownership` | reader timeline | none |
| `plan_progress` (table) | per plan: `claim` (`build.at`), `sent` and `tried` (progress bodies), `owed` (`failed`: sent again at the next pass; `refused`: once the board changes), `error`, `stopped` (403 `forbidden` for this claim: nothing more sent) | `plan_progress.publish_progress` / `publish_due` (w8) | the same, from `shared_docs.sync_open`'s pass | none (a new table; a newer claim starts its row afresh) |
| `plan_task_work` (table) | per plan worker: `branch` (its workspace's branch, kept whenever the workspace is removed, so also one named at launch) and `landed` (the commit its merge made on the session branch: a squash merge's own commit, not the branch tip) | `plan_ownership.keep_work`, from `workspaces.remove` and `workspaces.merge_back`; a release keeps each running worker's branch before stopping it (w7) | `release_build` (F4: `done` once `landed` is on the remote; `branches` after the workspace is gone) | none (a new table; `merges` is keyed by workspace and goes with it, so it is only a fallback) |

Additive changes in `db.py`: the `origin` column; the `plan_progress` table (w8), so a progress publish that did not land is sent again at the next event; and the `plan_task_work` table (w7), so a build given up still knows its workers' merges and branches after their workspaces are cleaned up, and after brindle stopped between stopping a worker and the release.

A block is never applied over a newer one: `plan_ownership.older` compares its latest time (`owner.since`, `assigned.at`, `last_release.at`, `build.at`) with what the share holds, and `apply_ownership` and `_remember` skip one read before a change applied here (a sync whose GET came before a Release, w7). `at_sync` then decides from what the share holds, not from the block it was handed.

## 4. Front-end specification

As the plan's front-end specification; this fixes names.

| Item | Spec |
|---|---|
| Type | `AnalysisDocDetail.design.ownership?: PlanOwnershipDTO \| null`; `DesignRecord` carries it through `loadRecords` (it already copies `design`) |
| Client methods | `takePlan(docId)`, `assignPlan(docId, to, {stopWorkers?, push?})`, `buildFromBoard(docId, rev)`, `releasePlan(docId, {note?, stopWorkers?, push?})`, `adminReleasePlan(docId, reason)`, each `POST` to section 2.2 and returning `PlanOwnershipReplyDTO`; `push` is sent only in answer to a 409 `unpushed` (`DaemonError.workers` names its workers): "Push and release/assign" sends `true`, "Release/Assign without them" `false`; a 409 `task_running` on either offers "Stop workers and release/assign" (`stopWorkers`); each choice sends the refused request again with what it first sent |
| Which actions show | exactly those `can` says; none when `ownership` is absent |
| A daemon without the routes | **corrects the plan**: "new app, old brindle" does *not* hide the block, because the daemon proxies the server's detail unchanged (`routes_read.py:1613`). w6 raises the daemon's `API_VERSION` from "1.0" to "1.1" (`src/brindle/daemon/app.py:37`, read as `api_version` `client.ts:471`); the app shows no ownership actions below 1.1 |
| Card states | the plan's table (Unassigned, Owned, Build claimed, Building, Shipped, Waiting for the owner's app); the viewer's own name as "you"; a card the viewer owns outlined; `owner.member == false` marked |
| Columns | `stageOf`: Shipped when `ownership.build.state == "shipped"`; Building when `ownership.build`; otherwise as today |
| Refusal | `DaemonError.code` in an inline `role="status"` line on that card; `taken`, `claimed` and `awaiting_owner_sync` name `holder.name`; `not_cloned` says to clone the repository; `ownership_off`, `not_shared`, `not_a_version`, `invalid_worker`, `conflict` and any other code share one generic line |
| Released card | `last_release.reason` shown as an admin's reason, apart from the owner's own `note`; "owner since" from `owner.since` |
| In flight | the button is disabled while its request is out; the reply is dropped if the viewer switched account or org meanwhile |
| Reader | byline "written by" and, when different, "owned by"; `taken` banner naming the owner, `builds` false; imported plan "written by X, built by you"; timeline lines |
| Tests | `libraryStages.test.ts` rows for the two rules; one board test with `library()` per card state and action, asserting `data-state`, not wording |

## 5. Safeguard tables

### 5.1 State × action × caller

States: **NA** not approved, **UN** unassigned, **OW** owned and unbuilt, **WA** approved before the release and awaiting its owner's sync (owned, no claim), **BU** build claimed or building, **SH** shipped. Callers: **Own** the owner while a member of an org the plan is in (an owner who is no longer a member has their access column's answers), **Aut** the author who is not the owner (edit access), **Edt** a teammate with edit, **Com** a teammate with comment only, **Adm** an org admin with read only (an admin with edit is **Edt** plus admin release), **Out** cannot read the plan.

Checks run in this order, on both sides (server spec 2.1): sign-in (else 401 `invalid_token`); request model (else 422 `invalid_request` with `fields`); can read (else 404 `not_found`); the write gates every design write has (403 `switch_off`, 403 `team_plan_required`, 503 `key_unavailable`); the server's setting (else 403 `ownership_off`: take, assign, release, admin release, and build by anyone but the owner); approved (else 409 `not_approved`: take, assign, build, release, and only while there is no build); **repeat** (the same actor's request whose effect is already in place answers 200 and writes nothing, whatever the caller's rights are now; section 5.2 defines each); migration lock (else 409 `awaiting_owner_sync` with `holder`: take, assign, build, release, to anyone but the owner); rights (else 403 `forbidden`); state conflicts, in the cell's order; the assignee (404 `not_found`) and the worker ids (422 `invalid_worker`); the write, which answers 409 `conflict` only after losing every one of the server's version races.

The repeat check comes before rights so that a caller who loses rights through their own action can still send it again: an owner with comment access who releases, or assigns the plan on, is **Com** when the second copy arrives and still gets 200.

Cells: ✓ 200 and written; = 200, nothing written (repeat); 403; ʳ the cell's answer, except 200 = for the actor whose request this repeats (5.2); T 409 `taken`; C 409 `claimed`; R 409 `task_running` when a task runs, else ✓ (the build is given up and recorded in `last_release`); S 409 `shipped`; N 409 `not_approved`; A 409 `awaiting_owner_sync`; — no such caller. Out is 404 in every row.

| Action | State | Own | Aut | Edt | Com | Adm | Out |
|---|---|---|---|---|---|---|---|
| take | NA | N | N | N | N | N | 404 |
| take | UN | — | ✓ | ✓ | 403 | 403 | 404 |
| take | OW | = | T | T | 403 | 403 | 404 |
| take | WA | = | A | A | A | A | 404 |
| take | BU | = | C | C | 403 | 403 | 404 |
| take | SH | = | S | S | 403 | 403 | 404 |
| assign | NA | N | N | N | N | N | 404 |
| assign | UN | — | ✓ | ✓ | 403 | 403 | 404 |
| assign | OW | ✓ (= to self) | ✓ | ✓ | 403ʳ | 403ʳ | 404 |
| assign | WA | ✓ (= to self) | A | A | A | A | 404 |
| assign | BU | R | 403 | 403 | 403 | 403 | 404 |
| assign | SH | S | 403 | 403 | 403 | 403 | 404 |
| build | NA | N | N | N | N | N | 404 |
| build | UN | — | ✓ | ✓ | 403 | 403 | 404 |
| build | OW | ✓ | ✓ | ✓ | 403 | 403 | 404 |
| build | WA | ✓ | A | A | A | A | 404 |
| build | BU | = (same rev), else C | C | C | 403 | 403 | 404 |
| build | SH | = (same rev), else S | S | S | 403 | 403 | 404 |
| release | NA | N | N | N | N | N | 404 |
| release | UN | — | 403ʳ | 403ʳ | 403ʳ | 403ʳ | 404 |
| release | OW | ✓ | ✓ | ✓ | 403 | 403 | 404 |
| release | WA | ✓ | A | A | A | A | 404 |
| release | BU | R | 403 | 403 | 403 | 403 | 404 |
| release | SH | S | 403 | 403 | 403 | 403 | 404 |
| admin-release | NA | 403 | 403 | 403 | 403 | owner still a member: 409 `not_approved`; owner gone: ✓ (the admin owns it; section 9) | 404 |
| admin-release | UN | 403 | 403 | 403 | 403 | 403ʳ | 404 |
| admin-release | OW, WA | 403 | 403 | 403 | 403 | ✓ (WA: also ends the lock) | 404 |
| admin-release | BU | 403 | 403 | 403 | 403 | ✓ (workers are not stopped; `done` from the last progress) | 404 |
| admin-release | SH | 403 | 403 | 403 | 403 | S | 404 |
| progress | NA, UN, OW, WA | 403 | 403 | 403 | 403 | 403 | 404 |
| progress | BU, SH | ✓ (current claim; = same content; SH stays shipped) | 403 | 403 | 403 | 403 | 404 |
| sync | NA, OW, BU, SH | = (✓ the first time, or when it brings the first `repo_key`) | 403 | 403 | 403 | 403 | 404 |
| sync | WA | ✓ | 403 | 403 | 403 | 403 | 404 |
| sync | UN | — | 403 | 403 | 403 | 403 | 404 |

Also: build while there is no build, with a `rev` that is not the judged revision, answers 409 `stale` (or `not_a_version` while the design has a live draft) with `rev`, after rights; with a build, the claim answers first (C or S), because a claim stands whatever later revisions do. Assign to someone who cannot read the plan, or is not in its people org, answers 404 `not_found` wherever the cell is ✓. Release of a plan whose only scope is its owner's answers 409 `not_shared` where the cell is ✓ and no build is claimed. Admin release without a reason answers 422 `invalid_request` before any cell (the request model). Progress from an older claim answers 403; a worker id not in the split of `build.rev` (progress, or `done` and `branches` of a release or assign) answers 422 `invalid_worker`.

`can` (what the card offers) is true only where the action would change something:

| `can.` | True when |
|---|---|
| any action | the viewer's cell is ✓ (never for = or ʳ: no "Take it" on one's own plan, no "Release" on an unassigned one) |
| `assign` in an R cell | no worker of the current claim's progress is `working` or `in review` (a claimed build with no progress yet counts as none running) |
| `release` in an R cell | always, for the build's holder: the button stays while workers run, and the release request itself answers 409 `task_running` until they are stopped (brindle's Release offers `stop_workers`). Mirrors the server's rule change (pawdelta-web e21a423; `progress.reply.json`) |
| `build` | also for the holder of a build in state `claimed` at the current revision: pressing Build again resumes an import that stopped (use case 21; the server answers = and brindle resumes) |

While the server's setting is off, every `can` is false.

### 5.2 Repeats

| Repeated request | Result | Test asserts |
|---|---|---|
| take by the current owner | 200 = | one audit entry, one notice |
| assign by `assigned.by` with `to` the current owner | 200 =, whatever the assigner's access now | one notice, one email |
| build by `build.by` at `build.rev` | 200 =; brindle resumes the import (`build_from_board` skips each step already done) | one claim, one local plan, one session |
| release by `last_release.by` of a plan still unassigned | 200 =, whatever the releaser's access now | one audit entry |
| admin release by `last_release.by` of a plan still unassigned | 200 = | one audit entry |
| release or admin release of an unassigned plan by anyone else | 403 (nothing of theirs to repeat) | no audit entry |
| progress with the same workers and session | 200 =, the item not rewritten | no notice |
| sync once `ownership_v` is set, with no `repo_key` to store | 200 = | one audit entry |
| app double press | one request (button disabled while out) | one call to the client |
| local import of a document already imported | `import_plan` finds the plan by `origin.doc_id` and `origin.rev`, owned by this account, live (approved, open, redirected or writing) and in a session not closed, and returns it; any other earlier import (another account's, another revision, `taken`, a closed session) is left as it is and the Build imports afresh | one plans row per live build |

### 5.3 Recovery at each step

Build (`build_from_board`):

| Stops after | Left behind | Recovery | Code |
|---|---|---|---|
| local checks | nothing | press Build again | `build_from_board` |
| the server's claim, reply lost | claim held, no local plan | next sync: `apply_ownership` sees `build.by == me` and no plan with `origin.doc_id` → resumes import (`resume_import`, from `at_sync` for a plan imported but not briefed and from `sync_open`'s `resume_imports` for a supervisor with no plan yet; with nothing local yet, pressing Build again resumes it) | `apply_ownership` |
| claim, before the supervisor row | claim held, no supervisor, no plan | Build again (repeat =) or next sync | `build_from_board` |
| supervisor row (`agents.spawn(..., defer_launch=True)`, no first message yet), during import | claim held, a supervisor with no plan, no committed plan (one transaction) | Build again or next sync: finds the supervisor that holds no plan and was made for `doc_id`, imports with its `root_id`; a launch with no plan after the import fails is stopped | `import_plan(root_id=supervisor)` |
| import, before the first message | approved local plan with `root_id` = the supervisor, which has had no brief | Build again or next sync: sends the first message once (it is recorded) | `build_from_board` |
| first message, before first progress | card "build claimed, not started" | next sync publishes progress | `publish_progress` |

An imported plan has a `root_id` from the start: `plans.root_id` is NOT NULL (`db.py:1276`) and a linked assign requires the plan's root to be the caller's (`plans.assignment` `plans.py:750`). So `build_from_board` creates the supervisor's agent row first and imports into its session; the supervisor is briefed only after the import commits.

Release (`release_build`):

| Stops after | Left behind | Recovery | Code |
|---|---|---|---|
| stopping workers (`stop_workers`) | some workers stopped, branches kept | release again: the stopped ones are no longer running, their branches are recorded | `release_build` |
| gathering work, or pushing the session branch (`push`) | nothing (a push that landed counts at the next gathering) | release again | `release_build` |
| the server's release, before the local plan is marked | server unassigned, local plan approved | release again (the stored claim still says this machine builds it: the same request, which the server answers as a repeat), or the next sync: `apply_ownership` marks it `taken` and holds its tasks; meanwhile the server refuses its Build and progress (403) | `apply_ownership` |

`tests/test_plan_taken.py::test_a_release_stopped_between_steps_is_finished_by_releasing_again` stops a Release after the server's release, before the local plan is marked, and releases again.

### 5.4 Race pairs

All four owner writes change one record under one version check; the loser is re-checked against the new state.

| Pair | First wins; the other | Test |
|---|---|---|
| take + take; build + build; build, then take | `taken` or `claimed` with holder | server races (w5); end to end (w11) |
| take, then build (by an editor) | build applies to the owned plan: the builder owns it, the taker is told | w5 |
| progress + progress | the item's own version check: the second re-reads and writes if different | w5 |
| take, then assign (UN) | assign applies (an unbuilt plan may be reassigned) | w5 |
| assign, then take (UN) | `taken` | w5 |
| build, then release (OW) | release 403 unless it is the builder's | w5 |
| release, then build (OW) | build applies to the unassigned plan | w5 |
| build, then assign | assign 403 unless the builder's | w5 |
| assign, then build | build applies, assignee told | w5 |
| admin release + anything | admin release applies (except on a shipped plan); the other is checked against an unassigned plan | w5 |
| progress + release or assign | progress for a gone claim 403; readers ignore an item whose `claim != build.at` | w5, w8 |
| any write + comment or sign-off | both apply (version re-read) | w5 |
| local: `apply_ownership` (sync) + the person's Build of the same copy | `plans.build` re-reads the share's `owner` in its transaction; a `taken` copy refuses | w7 |
| local: two Build presses (two windows) | `_PersonPlanAction` and the repeat rule: one claim, one import | w6 |

## 6. Use cases

The plan's 38, numbered as there, each with the task that implements it; 39 to 41 are added by this spec's findings.

| # | Use case (short) | Task |
|---|---|---|
| 1 | Teammate takes an unassigned plan; card stays; author told; nothing local | w2, w10 |
| 2 | Two take at once: one owns, the other told who | w2, w5 |
| 3 | Assign to another: owner at once, Inbox and email, "assigned by" | w4, w10 |
| 4 | Assigned to someone with comment access, who builds it | w4, w6 |
| 5 | Assign to oneself | w4 |
| 6 | Reassign an unbuilt plan: old and new owner told | w4 |
| 7 | Comment access: no actions offered; each refused if called | w3, w5, w10 |
| 8 | Not approved: no take, assign, build | w5 |
| 9 | Owner releases unbuilt plan: unassigned, not back to author | w2 |
| 10 | Teammate releases someone else's unbuilt plan: owner told | w2, w4 |
| 11 | Build started: teammate's release, reassign, Build refused | w5 |
| 12 | Owner releases a build: refused while running; done and branches recorded | w7 |
| 13 | Next builder: merged workers arrive done; branches reach supervisor | w6 |
| 14 | Admin release with reason: owner told, audited; non-admin refused | w4 |
| 15 | Owner presses Build: claim, import approved, new session, Building, linked task starts | w6 |
| 16 | Build on an unassigned plan: owner and builder in one step | w5, w6 |
| 17 | Build on another's unbuilt plan: ownership moves, previous owner told | w5, w6 |
| 18 | Two press Build: one builds, the other told | w5, w11 |
| 19 | Author builds own shared plan on its machine: local copy, claim made | w7 |
| 20 | Build without a checkout: stops locally, claims nothing | w6 |
| 21 | Import fails after claim: "claimed, not started"; pressing Build again and release both work | w6, w7 |
| 22 | Owner of a running build assigns it on: card back to Approved; assignee builds | w4, w7 |
| 23 | Second person's board: claimed, merged count, Shipped | w8, w10 |
| 24 | A machine that lost the plan publishes progress or a revision: refused | w3, w5, w8 |
| 25 | Owner who is not the author revises after Build: same document, review restarts | w3, w6 |
| 26 | A never-shared plan behaves as before | w10 |
| 27 | Author's copy after a change of owner: readable, not approvable or buildable | w7 |
| 28 | Author offline while the plan changes hands: cannot build; `taken` at sync | w7 |
| 29 | Handover carries its plan: new supervisor can revise it | w9 |
| 30 | Pre-release approved plan locked until owner's app syncs; admin release unlocks | w3, w7 |
| 31 | Old app's write to a plan it no longer owns: refused | w3 |
| 32 | Removed member: unbuilt plan released by teammate; building plan by admin; still author | w4 |
| 33 | Audit: one entry per owner or claim change and per refused race | w5, w12 |
| 34 | Each action sent twice: one audit entry, notice, email | w2, w4, w5 |
| 35 | brindle stopped after each Build step and after a release: recovers per 5.3 | w6, w7 |
| 36 | Each race pair on the real database, both orders | w5 |
| 37 | New app on old server: as today; old client on new server: refused where it should be | w10, w3 |
| 38 | Consistency checker reports nothing | w12 |
| 39 | The author's approval picks reach the builder's import (F1) | w7 |
| 40 | A released build whose worker branch was never pushed is recorded `pushed: false`, and the next supervisor starts that worker fresh (F4) | w7, w6 |
| 41 | Handover into a session that already holds its own open plan: the plan is not lost and no session holds two (F6) | w9 |

## 7. Answers to the plan's "not checked" items (brindle and app)

| # | Not checked | Checked fact | Changes |
|---|---|---|---|
| F1 | Whether the author's picks made at approval reach the server | They do not. `plans.decide` puts `picks` only in the local verdict JSON (`plans.py:1728`, `:1750`). `_send_votes` (`shared_docs.py:2081`) sends only `plan_docs.confirmed` (`plan_docs.py:1179`), which reads person votes from `plan_votes`; an unpicked decision falls back to `mine` only in the local approval record (`plans.py:1968`) | w7: at approval of a shared plan (and before its claim and its approval sign-off), cast each pick as the author's vote so `_send_votes` sends it. w6: `import_plan` takes, for each decision, the option whose `decisions[].votes[option]` (voter ids, current revision) include `ownership.author.id`. **Corrected on reconciliation**: not `decisions[].confirmed`, which is the *viewer's own* vote (pawdelta-web `analysis_designs.py:670`), so for a builder who is not the author it is their own vote or null. `tests/test_plan_take.py` holds w6 to it |
| F2 | How `repo_key` is matched to a checkout; multi-repo plans | **Corrects the plan**: brindle's plans carry no `repo_key` on the server, because brindle never sends one. `_post_new` (`shared_docs.py:813`) sends scope, files, title, source, design. Only analysis-doc uploads send one (`analysis_docs.py:250`), an HMAC (`orgkey.py:72`) of `repo_identity` (`orgkey.py:149`: smallest root commit, else normalised origin URL). **Corrected on reconciliation**: the server already accepts `repo_key` on every create, designs included, keeps it in the sealed payload and returns it in the detail and index entries; it needs no change. The split has no per-worker repo and `session_repos` (`db.py:291`) is local, so attached repos are not on the plan | w6: `_post_new` sends `repo_key` of the plan's primary repo (`visuals.repo_root`); for a share made before, `sync_owner` (w7) sends it in `POST …/ownership/sync {repo_key}`, which stores it once and never replaces it. Build matches it by computing the key for each known checkout, else `not_cloned`. Multi-repo plans import into the primary repo; attached repos are named in the supervisor's first message |
| F3 | Comment sync for a plan that did not start on this machine | `_import` (`shared_docs.py:1618`) only adds a revision to an existing `open` plan. `_own` (`:169`) requires `plan_shares.owner` = this account. `sync_open` (`:2701`) syncs only `open` and `redirected` plans, so after approval nobody's background sync pulls comments | w6: `import_plan` writes `plan_shares` with owner = builder. w7/w8: `sync_open` also syncs approved plans this account owns or builds |
| F4 | Whether worker branches are pushed before they merge | They are not. `merge_workspace` merges locally into the session branch (`pipeline.py:2178`). `git.push` (`git.py:1712`) is called only for the session PR (`daemon/routes_actions.py:1171`, `:1483`) and `open_pull_request` (`workspaces.py:1378`). "Merged" therefore means merged into a local session branch, invisible elsewhere until its PR lands | w7: `release_build` records a worker in `done` only when its merge has reached the remote (session branch pushed or PR landed); it offers to push the session branch first. Each unfinished branch is recorded with `pushed` from the remote |
| F5 | How the server tells clients which features it has | The synced review state has `features` (`shared_docs.py:113`), today only `live_restore`. The app needs none: the block's presence is the signal. The daemon's own features are not signalled (see section 4) | w6: bump `API_VERSION` to "1.1"; w10 gates actions on 1.1 |
| F6 | (use case 29) What a handover must carry | `handover_to` (`sessions.py:172`) moves parent ids, open items, tasks, session repos and waits; it never moves `plans.root_id`, the plan's `visuals` row (kind `plan`, `visuals.root_id`), `goal_doc_requests` (keyed by root), or the plan-scoped grants (`visual_scoped_grants`, `visual_person_words` source `grant:plan`, both cascade-deleted with the old agent). `open_plan` (`plans.py:328`) and `begin` (`:1198`) assume one holding plan per root, so moving a second holding plan into a live supervisor's session makes two | w9 (in progress on `fix/handover-carries-plan`): move those rows; when the destination supervisor already holds a plan, start a new supervisor (as handover already does for a busy goal) |
| F7 | (not in the plan) The base commit an imported plan was written against | Not recorded: `plans`, `plan_revisions`, `plan_versions` (`db.py:1274`, `:1307`, `:1326`) have no commit | w6: the new supervisor's first message tells it to update the base branch first; no new column |
| F8 | (corrects the plan, section 4) "New app, old brindle sees no ownership block" | False: the daemon proxies the server's detail unchanged (`routes_read.py:1613`) | w10 gates on `api_version` |

## 8. Stubs

Every stub this task added, and the task that replaces it. The final task (w12) proves none is left: `grep -rn "NotImplementedError" src/brindle/plan_ownership.py` finds nothing and every test below passes without `xfail`.

| File | Symbol | Replaced by | Failing test (strict xfail until then) |
|---|---|---|---|
| `src/brindle/plan_ownership.py` | `take` | w6 | via the local route tests w6 adds |
| `src/brindle/plan_ownership.py` | `assign` | w6 | as above |
| `src/brindle/plan_ownership.py` | `admin_release` | w6 | as above |
| `src/brindle/plan_ownership.py` | `build_from_board` | w6 | `tests/test_plan_take.py::test_build_imports_the_approved_plan_and_a_linked_assign_starts` |
| `src/brindle/plan_ownership.py` | `import_plan` | w6 | same test |
| `src/brindle/plan_ownership.py` | `release` | w7 (done) | `tests/test_plan_taken.py::test_a_release_stopped_between_steps_is_finished_by_releasing_again` |
| `src/brindle/plan_ownership.py` | `release_build` | w7 (done) | the same, `…::test_a_release_that_stops_a_worker_and_then_stops_names_its_branch_when_repeated`, `…::test_a_build_given_up_records_only_merges_that_reached_the_remote` (F4: real worktrees, squash merges, workspaces removed), `…::test_assigning_a_build_held_here_to_a_teammate_sends_the_work_done` |
| `src/brindle/plan_ownership.py` | `apply_ownership` | w7 (done) | `tests/test_plan_taken.py::test_authors_copy_cannot_be_built_once_someone_else_owns_the_plan`, `…::test_authors_copy_comes_back_once_the_plan_is_handed_back`, `…::test_a_sync_read_before_a_release_landed_leaves_the_build_released`, `tests/test_plan_take.py::test_a_build_stopped_after_its_claim_is_resumed_by_the_next_sync` |
| `src/brindle/plan_ownership.py` | `sync_owner` | w7 (done) | `tests/test_plan_taken.py::test_release_of_a_plan_awaiting_its_owners_sync_claims_the_build_here_first` |
| `src/brindle/plan_ownership.py` | `publish_progress` | w8 (done; a delegation to `plan_progress.publish_progress`) | `tests/test_plan_progress_publish.py::test_merging_a_plan_task_publishes_its_state_to_the_library` |

w7 also added:

- `plan_ownership.cast_picks` (F1), called from the approval transactions of `plans.decide` and `plans.approve_version` (`…::test_approving_a_shared_plan_casts_its_picks_as_the_authors_votes`).
- `plan_ownership.claim_at_build` (use case 19), called by `plans.build` before its transaction for a shared plan written here: the Library's claim at the version's revision. A gateless approval this account hasn't signed is signed first, the author's votes before it (`_sign_approval`), since the Library counts such a plan approved only then; so the app's Approve, which builds at once, is claimed. Only a refusal of the build route (claimed by someone else, not the owner, stale) refuses the Build, with its reason. Anything else lets the Build go ahead and the next sync signs and claims it: a Library that can't be reached (offline, a server error, signed out), or another refusal (an org's switch, a rate limit), including the build route's `not_approved` when the sign-off before it couldn't be sent. A Build `plans.build` would refuse here (a newer version, a shut gate, a held approval that changed) claims nothing (`…::test_building_a_shared_plan_written_here_claims_it_on_the_library`).
- `plan_ownership.at_sync`, called from `shared_docs._sync` after its send, whether or not the send went through (`finally`), so an approval's sign-off and claim follow the answers and votes the send carries. The block itself is applied earlier, after the pull and before the send (`apply_view`), so a send that fails never keeps a copy from becoming `taken`. It applies the design's block. For the owner it runs `sync_owner` while the plan awaits it, the Library holds no `repo_key`, a version builds here with no claim stored, or an approved version has no sign-off from this account and no review gate. It also resumes an import of a build this account holds (`resume_import`, the recovery row "the server's claim, reply lost" in 5.3).
- `plan_ownership.refresh_taken` and `resume_imports`, called from `shared_docs.sync_open`'s pass. The first reads each `taken` copy's design so a copy handed back comes back; only its ownership is read, never its revisions, and a copy whose session the person closed is no longer read. A resume never touches an import of that revision the person closed (its session or the plan): only their Build imports afresh. The second resumes the import of a Build that stopped after making its supervisor and before importing.

A release or assign checks everything it can locally (`to`, a secret in the note, unpushed merges) before it stops a worker or pushes. It checks again for running workers after stopping them and after gathering the work.

Not stubs, and final: route paths, request builder, refusal codes and `refusal`, `TAKEN`, `IMPORT`, `VIA_BOARD`, `Origin`, the DTOs. w9's test is written by the handover worker on its own branch.

## 9. Reconciliation with the server spec

Against pawdelta-web `docs/specs/plan-ownership-server.md` section 10 on `design/plan-ownership-server-spec`. Every "brindle to change" item is applied here, in the tables above, `plan_ownership` (codes, `REFUSALS`, `COMMON_REFUSALS`, `REFUSAL_EXTRA`, `SYNC`), the DTOs (regenerated into `app/src/api/schema.ts`) and the fixtures, which are now the server's files:

| # (server 10.2) | Change |
|---|---|
| 9 | A plan the caller cannot read: 404 `not_found` (was 403) |
| 10 | Times are ints; `claim` echoes `build.at` unchanged; `Origin.built_at` is an int |
| 11 | Progress `session` is the supervisor's agent id |
| 12, 13, 24 | The block's `owner.since`, `build.session`, and `holder` on `awaiting_owner_sync`, read into the DTOs and passed on |
| 14 | An admin release's reason is `last_release.reason` (its `note` null) |
| 15 | Admin release without a reason: 422 `invalid_request` with `fields` (was `invalid`) |
| 16 | Build by anyone but the owner while awaiting owner sync: 409 `awaiting_owner_sync` (the design's migration rule: "cannot change owner or be built by someone else") |
| 18-22 | Take of a claimed or shipped plan: `claimed` / `shipped` (was `taken`); build of a shipped plan by someone else: `shipped` (was `claimed`); assign by the owner, and admin release, of a shipped plan: `shipped` (was 403); release of a plan not approved: `not_approved` (was 403) |
| 23 | With a build, the claim answers before `stale` |
| 25 | New codes `ownership_off`, `not_shared`, `not_a_version`, `invalid_worker`, `conflict` (and the common `invalid_token`, `invalid_request`, `not_found`) |
| 26 | Assign takes `note`, `done`, `branches` when a started build is given up |
| 27 | The sync route, sent by `sync_owner` (w7) |
| F1, F2 | Section 7, both corrected |

Later server changes, mirrored here (w7, against pawdelta-web `brindle/session-3`):

| Server | Change here |
|---|---|
| 33de1a8: admin release of a plan not approved makes the admin its owner only when the owner has left (no longer a member of an org the design is in); while the owner is still a member, 409 `not_approved` and nothing changes, as the approved design says ("Ownership of an unapproved plan changes only through an admin, for someone who has left"). This settles the item formerly left for the person | `not_approved` joins the admin-release refusals (section 2.1, 5.1, `REFUSALS`); fixtures `admin-release.not_approved.json` (the server's copy) and `local/admin-release.not_approved.json` |
| e21a423: `can.release` stays true for a build's holder while its workers run; the release request still answers 409 `task_running` | section 5.1's `can` table; `progress.reply.json` (`can.release` true) |
