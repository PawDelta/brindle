# Plan drafts and versions

Design for plan v_bc33c9bb3493, split w10. Design only: the code below is stubs
(`NotImplementedError`) and `tests/test_plan_versions.py` holds one strict-xfail
test per part. A worker who writes a part takes its test's `@unwritten` mark off.
`read_plan` couldn't open the plan from the worker session that wrote this, so
the design follows the task brief's summary of the plan.

## The model

- A plan is a **Draft** while it is being written: quiet. No reviewer is asked or
  told, and no build gate applies.
- **Ask for approval** freezes the draft as **Version N** (1, 2, ...). Only now are
  reviewers asked.
- **Approval is per version.** A sign-off or approval on version N never counts
  for N+1.
- **Build** is the person's action, on the latest version only, once it is
  approved.
- **A new draft while version N builds pauses it** ("Building paused"). The
  plan's queued work waits. Running workers are left running: pausing never
  stops a process. The person is told three ways (Inbox card, reader banner,
  session chat line) and has two ways out: build version N+1 (ask, approve,
  build), or discard the draft so N resumes with no new approval.
- **Earlier versions are Archived**: read-only, kept, reachable from the
  reader's version picker.
- **Every plan is saved to the Library**, private (scope `user`) until shared.
  The Library shows one row per plan, at its latest version.

## Data layout

New table, created in `SCHEMA` next to `plan_revisions` (db.py ~1306):

```sql
CREATE TABLE IF NOT EXISTS plan_versions (
    plan_id TEXT NOT NULL REFERENCES plans(id) ON DELETE CASCADE,
    version INTEGER NOT NULL,      -- 1, 2, ...: the person's numbering
    rev INTEGER NOT NULL,          -- the plan_revisions row frozen as this version
    state TEXT NOT NULL,           -- asking | approved | building | paused | archived
    asked_by TEXT NOT NULL,        -- person | teammate:<sub>
    asked_at REAL NOT NULL,
    approved_at REAL,
    built_at REAL,
    paused_at REAL,                -- set while a draft pauses it; NULL once it resumes
    archived_at REAL,
    library_rev INTEGER,           -- the Library's frozen revision (POST /design/freeze); NULL unshared
    PRIMARY KEY (plan_id, version)
);
```

New columns:

- `plan_revisions.discarded_at REAL`: a discarded draft's revisions are kept as
  history and never become a version.
- `plans.library_doc_id TEXT`: the plan's one Library document, private or
  shared. When the plan is shared, `plan_shares.doc_id` names the same document,
  because `shared_docs.ensure_doc` reads this column before it creates one.

There is no draft column. A draft is open when the plan has no version yet, or
when `plans.rev` is not the latest version's `rev`. `start_draft` writes a
revision (source `draft`, holding the version's text) so that condition holds
right away. `discard_draft` moves `plans.rev` back to the version's `rev`.
New revisions are numbered `MAX(rev)+1` (`DB.next_plan_rev`), so a number used
by a discarded revision is never reused. Callers that compute `p["rev"] + 1`
today (`plans.propose`, `plan_docs._apply`, `plan_docs._restore`,
`shared_docs._import` and `_carry_over`) switch to it.

`plans.state` keeps its values, so `holding()` and everything that reads it are
unchanged:

| plans.state | phase |
|---|---|
| writing, open, redirected | draft (an open draft), or asking/approved (a version and no draft) |
| open, with version N `paused` | paused: the draft holds N's queued work again |
| approved | building |
| cancelled, superseded, closed | unchanged |

### Migration (`DB.migrate_plan_versions`, run once from the migration block ~2828)

- Add the table and columns. `discarded_at` starts NULL everywhere.
- `approved` plans: version 1 at `decision.rev`, state `building`. Its
  `asked_at`, `approved_at` and `built_at` are all `decision.at`: today one
  approval was all three.
- Open or redirected plans whose share is frozen (`plan_shares.review.draft.frozen`
  is an int): version 1, state `asking`, `library_rev` set to that frozen value,
  `rev` set to the local revision `plan_share_revs` maps it to (else `plans.rev`).
- Every other plan: no version, so it is a draft. Earlier revisions are not
  versions, because nobody asked for approval on them.
- `plans.library_doc_id = plan_shares.doc_id` where shared. An unshared plan's
  first `save_to_library` adopts the oldest Library document whose
  `source.ref` is the plan id (the lookup `shared_docs._find` makes, without its
  `design` filter), else it creates one. Copies left by earlier approvals stay
  where they are and are never deleted.

## State machine

```
            propose / begin
  (none) ───────────────────▶ DRAFT ◀────────────── start_draft (not building)
                                │ ask_for_approval(rev)        ▲
                                ▼                              │
                         ASKING  (vN asking) ──────────────────┤
                                │ approve_version(vN), gate ready
                                ▼                              │
                         APPROVED (vN approved) ───────────────┘
                                │ build(vN): latest, approved, no draft
                                ▼
                         BUILDING (vN building) ◀───────┐
                                │ start_draft           │ discard_draft (no new approval)
                                ▼                       │
                         PAUSED (vN paused, draft) ─────┘
                                │ ask_for_approval: v(N+1) asking, vN stays paused
                                ▼
                         ASKING ─▶ APPROVED ─▶ build(v(N+1)): v(N+1) building, vN archived
```

- Versions only move forward: asking → approved → building ⇄ paused → archived.
  When version N+1 starts building, every earlier version is archived. Archiving
  never deletes a version's revision, threads or sign-offs.
- Changes requested on a version mean the supervisor's next revision. That
  revision is `start_draft(author="supervisor")`. Today's `redirected` state is
  a draft.
- After version N+1 is asked, a paused N cannot be resumed: the frozen N+1 is
  no longer a draft that could be discarded. N stays paused until a later
  version builds (decision taken here; the plan didn't settle it).
- `build` is refused while a draft is open, so you discard the draft or ask
  first. An unshared plan's reader may offer one button that runs ask, approve
  and build in order; each step is recorded on its own.
- `cancel` and `close_with_session` are unchanged. They close the plan whatever
  its versions are.

## Signatures and worker regions

Line numbers are as of this commit. Each part is one test, and each region
belongs to one worker.

| Part (test) | Stubs (file:lines) | Also touches |
|---|---|---|
| P2 `ask_freezes_version`, first, everything needs it | `plans.ask_for_approval` plans.py:1909-1916; `DB.migrate_plan_versions`, `plan_versions`, `latest_plan_version` db.py:6631-6646 | `SCHEMA` (db.py ~1306), migration block (~2828); `live_docs._library_freeze`; DocFreeze.tsx |
| P1 `draft_is_quiet` | `plans.phase` 1895-1900, `plans.is_quiet` 1902-1907 | `plans._gate` (419): None for a draft; `shared_docs.ask_to_sign` (744) and `set_reviewers` (770) skip asking while quiet |
| P3 `no_approval_carries` | `plans.approve_version` 1918-1925, `plans.version_gate` 1927-1932 | `_gate`'s `same_revision` keyed on the version's `rev`/`library_rev`; `settle_held_approval` (1365) |
| P4 `build_only_latest` (after P3) | `plans.build` 1934-1940 | `decide` (1509): its release (`_dispatch_approved_tasks`, 1681) moves to `build` |
| P5 `new_draft_pauses_and_tells` | `plans.start_draft` 1942-1948, `pause_notice` 1950-1955, `paused_inbox_items` 1957-1961; `plan_docs.require_draft` plan_docs.py:1397-1403 | `plan_docs._editable` (461) replaced by `require_draft`; `PlanDTO.paused`; Inbox card; reader banner; chat line |
| P6 `discard_draft_resumes` (after P5) | `plans.discard_draft` 1963-1969; `plan_docs.discard_draft_revisions` 1405-1409; `DB.next_plan_rev` db.py:6648-6650 | the `p["rev"] + 1` callers above |
| P7 `build_next_version_resumes` (after P4, P5) | the archive-and-resume step inside `plans.build` | nothing else |
| P8 `plan_flow_end_to_end` (last) | `plans.save_to_library` 1971-1975; `plan_docs.version_dto` 1411-1416, `versions_dto` 1418-1420 | replaces `plans._to_library` (1827); `local_library.update` for "store off"; reader version picker |

```python
# plans.py
phase(db, plan_id) -> str                                   # draft | asking | approved | building | paused
is_quiet(db, plan_id) -> bool
ask_for_approval(db, plan_id, rev, *, approval, now=None) -> {"version", "rev"}
approve_version(db, plan_id, version, *, approval, now=None) -> dict
version_gate(db, plan_id, version) -> dict | None
build(db, plan_id, version, *, approval, now=None) -> dict  # refuses not_latest, not_approved, draft_open
start_draft(db, plan_id, *, author, now=None) -> {"draft_rev", "paused"}
pause_notice(db, root_id) -> {"plan_id", "version", "draft_rev", "ways_out"} | None
paused_inbox_items(db, repo_root) -> list[InboxItemDTO]     # kind "plan_paused"
discard_draft(db, plan_id, *, approval, now=None) -> dict
save_to_library(db, plan_id, *, now=None) -> str | None
# plan_docs.py
require_draft(db, p) -> None                                # refuses frozen, archived
discard_draft_revisions(c, plan_id, keep_rev, at) -> list[int]
version_dto(db, plan_id, version) -> dict
versions_dto(db, plan_id) -> list[dict]                     # newest first, latest marked, draft first
# db.py (DB)
migrate_plan_versions() -> None
plan_versions(plan_id) -> list[dict]
latest_plan_version(plan_id) -> dict | None
next_plan_rev(c, plan_id) -> int
```

The three ways the person is told about a pause all come from `pause_notice`:
the Inbox card (`paused_inbox_items`, merged into the Inbox like
`visuals.inbox_pending`), the reader banner (`PlanDTO.paused`), and the
session chat line (a `plan.paused` bus event, which the app shows in the
session's chat).

## How it maps onto today's code

- **DocFreeze.tsx.** `LiveStrip`'s "Freeze for approval" button becomes "Ask
  for approval" and calls `ask_for_approval`, which still freezes through the
  Library for a shared plan (`live_docs._library_freeze`). `LockStrip` ("rev X
  is locked for approval") becomes "Version N · asking for approval" and shows
  the local version, not the Library's rev. Its **Reopen** button, which today
  withdraws sign-offs and unlocks the same version, becomes **Start a new
  draft** (`start_draft`): version N is never edited again, and its sign-offs
  stay on it without counting for N+1. The Library's `/reopen` is not used for
  plans any more.
- **plan_revisions.** Rows are unchanged, apart from `discarded_at`. A version
  is a pointer from (plan, version) to a rev. `plan_docs.revision_dto` and the
  history list mark the revisions that are versions, and the discarded ones.
- **plan_shares / plan_share_revs.** Unchanged. `plan_versions.library_rev` is
  the Library rev that `record_freeze` / `_observe_frozen` see, so a freeze
  made in another window or on another machine fills it in. Reviewer requests
  wait for `ask_for_approval`.
- **The gate in plans.py.** `_gate` answers None while the plan is a draft
  (quiet). Otherwise it answers for the latest version: `same_revision` checks
  that the version's `library_rev` is the Library's frozen rev, and only
  sign-offs with `s["rev"] == library_rev` count (`live_docs._frozen_version`
  already filters this way). Its `p["state"] == "approved"` branch ("closed:
  building") reads the version's state. `decide` stops releasing work:
  approving a version only approves it, and `build` releases.

## The Library: what it can hold today

Read from `src/brindle/pro/shared_docs.py`, `analysis_docs.py`,
`live_docs.py`, `shared_reader.py` and `local_library.py`.

**Can it hold a non-live draft? Only for a private plan, or a shared plan
whose document already has a live draft.**

- Every document is created private: `POST /analysis-docs` with
  `scope: {kind: "user", id: <owner>}` (`shared_docs._create`,
  `analysis_docs.upload`). Teammates see it only after `POST .../share`. So a
  never-shared plan's draft can be saved as ordinary revisions, and nobody is
  told.
- A shared document without a live draft takes text only as
  `POST /design/revisions`, and each one becomes the head. Teammates read the
  head, and the gate counts sign-offs on it. That is not quiet.
- A shared document with a live draft (`GET /design` → `draft`, the relay at
  `/design/live`) keeps the draft apart from its versions. Only
  `POST /design/freeze {rev}` makes a version, and the Library refuses
  revisions while the draft exists. That matches the model, with one caveat:
  collaborators with access see the live draft, so quiet means nobody is told,
  not that the draft is hidden. The client never creates a live draft, though;
  it only reads one (`shared_docs._draft`, `GET /design/draft`). Whether a
  document has one is the server's choice.
- The analysis-doc drafts (`PUT /analysis-docs/{id}/draft`, `/draft/publish`,
  `DELETE /draft`) are non-live, but they are keyed by session and branch,
  publishing merges sections instead of freezing a version, and nothing shows
  they work for `/design` documents. They don't fit.

**Server change needed:** open a live draft on every design document, at
create (`POST /analysis-docs` with `design: {..., "live_draft": true}`) or on
demand (`POST /design/draft`). With that, a shared plan's draft is always the
live draft and only a freeze makes a version. The server must also send
reviewer notifications only on freeze, never on draft edits, and compute
`ready` from sign-offs on the frozen rev alone. The client can't see either of
those from here, so they need checking against pawdelta-web.

**Can it list a plan's versions with the latest marked? No.**

- The document list (`GET /analysis-docs?scope_kind=user&...`) has one row per
  document, with its newest `version`. That gives one row per plan once each
  plan is one document, which isn't true today: `plans._to_library` uploads a
  new document on every approval (`analysis_docs.upload` always calls
  `POST /analysis-docs`), and a shared plan's approval adds a second document
  beside the shared one. `save_to_library` fixes this on our side by writing to
  `plans.library_doc_id`.
- For one document, `GET /design` returns `revisions` (`{rev, author, source,
  title, changed, at}`), the head `rev`, and `draft.frozen`, which is only the
  version frozen right now. `GET /design/revisions/{n}` reads any revision.
  Nothing marks which revisions were frozen as versions, and a reopened version
  leaves no trace there; brindle records freezes and reopens only locally, as
  `plan_history_events`. `POST /analysis-docs/versions` gives only each
  document's newest version.

**Server change needed:** `GET /design` adds `versions: [{version, rev,
frozen_at, by, state}]` and `latest_version`, kept for good (a later freeze
archives a version, never drops it), and each document-list row carries
`latest_version`. Until then, brindle lists versions from its own
`plan_versions`. A teammate reading through the Library sees revisions, the
current frozen one, and no version numbers.
