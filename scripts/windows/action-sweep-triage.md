# Windows action sweep: triage

`scripts/windows/action_sweep.py` starts the daemon on the Windows VM, as
`mvp_demo.py` does (temp `BRINDLE_HOME`, temp git repo, its own psmux server).
It then calls every route in `src/brindle/daemon/api-schema.json`. The Mac half
also scans `app/src/api/*.ts` (and every other non-test file under `app/src`)
for the paths the app calls. It checks each one maps to a schema route and was
called. The results are in `action-sweep.json` (VM user name redacted as
`<user>`).

Run it from the Mac with `python3 scripts/windows/action_sweep.py [--keep]`.
It syncs this worktree to the VM itself, with winvm_run's config. It doesn't go
through `winvm_run.py` because that tool cuts each output line to 300
characters, and the report comes back as one line.

## Coverage

The JSON comes from commit `1ce04468`, run on the VM. Every route in the schema
was called or is skipped with a reason. Each route has one outcome:

| Outcome | Meaning | Routes |
|---|---|---|
| `ok` | at least one call answered 2xx/3xx, so its code ran | 129 |
| `refused` | every call answered 4xx: called, but **not exercised** (`why` says which answer) | 140 |
| `fail` | a 5xx, no answer, or a job that failed with `internal` (a job failing with another code, like §8's, shows as `ok` with its job state recorded) | 7 |
| `skipped` | not called: outside account, money, or shared state | 18 |
| `not_called` | | 0 |
| **Total** | | **294** |

The app scan found 264 distinct routes the app calls. The sweep called all of
them (`summary.app_routes_not_called` is empty).
`summary.app_routes_not_exercised` lists the 121 app routes whose
calls were all refused. Only one path the app names matches no route (§9).

Every phase ran:

* settings, repos (including a clone of a public repo over https),
  knowledge
* a session whose supervisor assigns a Haiku worker
* that worker's workspace (diff, sync, review, merge, rewind, remove)
* handover and close
* a scratch session transferred into the sweep's repo
* practice run start and end
* `brindle daemon stop` and a restart, then the Claude trust call into a
  Claude config folder of the run's own

### Not exercised (called, refused before the route's code ran)

Grouped by the answer. Each route's `why` in the JSON names it.

* **402 `not_entitled` (56):** Pro and cloud routes on an install without an
  entitlement. Exercising them needs a paid account.
* **404 `not_found` (52):** routes on an object the sweep can't make without
  an account or another person: plans and their sharing, review and threads
  (42), visuals (9, only made by a worker's `publish_visual`), handovers, inbox
  items, KB docs, kept visuals, library designs, permission asks, and a
  provider-switch offer. Also:
  * `POST /v1/providers/{provider}/use-mine`: there is no Codex sign-in on the
    VM to use.
  * `POST /v1/sessions/{root}/continue`: a real failure. It answered "no paused
    sessions here" right after a pause that answered 200 (§7).
* **400 (17):** the sweep's input was refused:
  * Org settings, org permissions and review policies (5) need an org.
  * Plan decide/people/sign-off (4) need a plan.
  * Holds (2) are agent-only and need a peer pid (see "Not bugs").
  * `POST /v1/coordinator/undo` needs a real coordinator event.
  * `POST /v1/share-links/design` needs a real share link.
  * analysis-docs `destination`, `share` (POST/DELETE) and `map` want a
    signed-in library.

  None of these looked like a Windows problem; I didn't chase their exact
  input further.
* **403 `forbidden` (5):** `/v1/jobs*` and `/v1/launch-env`, agent-only over
  TCP (see "Not bugs").
* **409 (7):**
  * `chat/send` and `chat/queue/{id}/send-now`: a real failure (§6).
  * `goal/plan-offer` and `visual-offer`: no offer was open (`stale`).
  * The three plan `share-link` routes need a plan in the library.
* **401 `signed_out` (2):** account routes.
* **422 (1):** `POST /v1/providers/{provider}/trust`: a real failure (§4).

### Skipped (not called)

They need an outside account, cost money, or write to state the VM's other
brindle runs share:

* the brindle account sign-in, org link and org switch
* GitHub connection and PR posting
* provider sign-in, logout, consent and installs
* engine upgrade
* the Codex hook setup
* sending the active ping

Each is listed in `SKIPPED` (and in the JSON) with its reason.

## Failures, by root cause (worst first)

### 1. `routes_actions` file-edit helpers use POSIX-only `os` calls

The session's and the worker's file view and editor fail on every call.

* **Routes:** `GET/PUT/DELETE /v1/sessions/{root}/file` and
  `GET/PUT /v1/workspaces/{id}/file` (the workspace route has no DELETE).
* **Observed:** all five answered 500 with
  `AttributeError: module 'os' has no attribute 'O_DIRECTORY'`. The sweep
  waited for the agent to go idle first, so the edits reached the code:
  * GET: `routes_actions._edit_dir` (line 829) via `read_edit_target`.
  * Session PUT: `commit_edit` (line 938) → `_edit_dir`.
  * Session DELETE: `commit_edit` (line 948) → `read_edit_target` (line 868).
  * Workspace PUT: `edit_file` (line 1021) → `commit_edit`.
* **Other Windows gaps in the same code:** `_replace` and `commit_edit` also
  use `dir_fd=`, `src_dir_fd`/`dst_dir_fd`, `O_NOFOLLOW`, `O_NONBLOCK` and
  `os.fchmod`. Windows has none of these (on Python 3.12, `os.supports_dir_fd`
  doesn't contain `os.open`; probed on the VM).
* **Fix:** add a Windows branch that walks the path component by component.
  For each component, check with `os.lstat` / `os.path.realpath` that it is
  not a link or junction and that it stays under `ws.path`. Then open and
  replace by path (`os.replace` with a temp file in the same folder). Skip
  `fchmod`. Keep the dir_fd path for POSIX.
* **Task:** `src/brindle/daemon/routes_actions.py` (`_edit_dir`,
  `read_edit_target`, `_replace`, `commit_edit`), plus
  `tests/test_daemon_actions*.py`. Simulate Windows there by monkeypatching
  `os` attributes away, as `tests/test_disk_cleanup.py` does for `trash`.

### 2. `attachments.attach` uses `O_DIRECTORY`

Pasting or dropping a file into an agent fails.

* **Route:** `POST /v1/agents/{id}/attachments`.
* **Observed:** 500 at `attachments.attach` (line 219).
* **Also affected:** the same module's `_open_component` / `_open_regular`
  (lines 130–151), which use `dir_fd`, `O_NOFOLLOW` and `O_NONBLOCK`.
  `chat.materialize_attachments` reaches the same code.
* **Fix:** the same kind of Windows branch as task 1: by path, after a
  no-link check. The two could share a small helper module, e.g.
  `src/brindle/safe_path.py`, used by both.
* **Task:** `src/brindle/attachments.py`, plus its test. If both tasks share
  the helper, do this one after task 1, or do both in one branch.

### 3. Worktree removal: `trash._move` called `ctypes.CDLL(None)` (fixed here)

* **Route:** `POST /v1/workspaces/{id}/remove`, and every session close that
  removes worktrees.
* **Observed (first run):** 500 with
  `TypeError: argument of type 'NoneType' is not iterable` from
  `ctypes.CDLL(None)` in `trash._move`, via `git.remove_worktree` →
  `trash.put`.
* **Cause:** Windows has no default C library to load, so the call raised
  before the `TrashUnavailable` fallback that deletes the checkout in place.
* **Fixed:** a one-line change in this branch.
  `libc = ctypes.CDLL(...) if sys.platform in ("darwin", "linux") else None`
  now sends Windows to that existing fallback. The regression test is
  `tests/test_disk_cleanup.py::test_a_worktree_is_removed_where_the_trash_has_no_exclusive_rename`.
  It fails on base (checked with `brindle baseline`). Every later VM run
  answered 200.
* **For the supervisor to check:** on Windows a removed worktree is now
  **deleted for good**, not moved to a trash it can be restored from. Check
  that the app and docs don't promise recovery there (e.g. "moved to the
  trash" wording, or an undo).
* **Follow-up (not done):** a real Windows trash would need `MoveFileExW`
  without `MOVEFILE_REPLACE_EXISTING`, which is an exclusive rename. File:
  `src/brindle/trash.py` (`_move`).

### 4. Claude Code folder trust silently fails, and leaves a lock behind

* **Route:** `POST /v1/providers/claude/trust`. It answered 422 `not_stored`.
  The same lock is used by `_seed_claude_theme` / `_update_config` at launch.
* **Cause:** `providers._claude_lock` makes `<.claude.json>.lock` with
  `os.mkdir`. It then builds `_ClaudeLock`, whose `__init__` calls
  `os.open(dir, O_RDONLY)`. Windows refuses that with `PermissionError`
  (errno 13; probed on the VM). The error is raised before the `try` that
  releases the lock, so the lock folder stays.
* **Proof:** the sweep now runs this call against a Claude config folder of
  its own (`CLAUDE_CONFIG_DIR` and `BRINDLE_CLAUDE_CONFIG_HOME` under the run's
  temp folder). After the call, `.claude.json.lock` was left there
  (`restart` in the JSON), and the sweep removed its own lock. From then on,
  every brindle write to that file, and Claude Code's own writers, wait for
  the lock to go stale. Then brindle takes it over and leaks it again.
* **Effect:** a worker on Windows can stop at Claude Code's "trust this
  folder?" dialog, which `after_launch` only answers for 30 seconds.
* **Left on the VM:** the first two runs made this call against the VM's
  shared config, before the sweep had its own. They left
  `~\.config\brindle\config\claude\.claude.json.lock`. I left that folder in
  place, because brindle and Claude Code both take over a stale lock. Remove
  it by hand if wanted.
* **Fix:** on Windows, identify the lock folder without an open handle. Use
  `os.stat(path)` with `st_ino`/`st_dev`, which Windows fills from its file
  ID. Also release the folder if building `_ClaudeLock` fails.
* **Task:** `src/brindle/providers.py` (`_ClaudeLock`, `_claude_lock`), plus
  `tests/test_providers*.py`.

### 5. Crashes the sweep could not reach: routes refused first, found by a static scan

The routes below answered 402 (no entitlement) or 403 (agent-only over TCP)
before reaching this code. I checked each line for a platform guard and found
none. **They have not been run on Windows.**

* `repos._owned` (`src/brindle/repos.py:99`): `os.getuid`, which Windows
  doesn't have. `POST /v1/sessions/{root}/repos` (attach a repo, Pro) would
  answer 500 once entitled.
* `jobs._read_job_log` (`src/brindle/jobs.py:1021`): `O_NOFOLLOW`/`O_NONBLOCK`.
  Reached by `GET /v1/jobs/{id}` and the `job_status` MCP tool.
* `jobs_progress._local_history_secret` (`src/brindle/jobs_progress.py:354`,
  `:369`): `O_NOFOLLOW`, `O_NONBLOCK`, `os.getuid`.
* `jobs_executor._observe_wrapper_record` (`src/brindle/jobs_executor.py:1000`):
  `O_NONBLOCK`.
* `company_identity._remember_launch` (`src/brindle/company_identity.py:239`):
  `os.fchmod`, which Python 3.12 on Windows doesn't have (it arrived in 3.13).
  It is under `except OSError` only, so the `AttributeError` escapes.
* `tmux.socket_dir` (`src/brindle/tmux.py:1396`): `os.getuid`. Its callers in
  `tmux.py` near lines 1412, 1435 and 1444 need checking for whether the psmux
  path ever reaches them.

**Fix split:**

* `repos.py` + `company_identity.py`: one-liners (`hasattr` guards). Each needs
  its own regression test.
* `jobs.py` + `jobs_progress.py` + `jobs_executor.py`: one task, the job log
  and record reads on Windows.
* `tmux.py`: check against psmux. Decision a7219f63 applies.

### 6. Chat delivery aborts mid-paste and then blocks every later send

* **Context:** `chat.SUPPORTED = False` (the owner's decision of 2026-11-18),
  so the app doesn't mount its message box today and nobody reaches these
  routes from the UI. They matter once the box is turned back on.
* **Routes:** `POST /v1/agents/{id}/chat/send` answered 409 "the agent is not
  ready for chat input". The sweep had first waited for the supervisor to go
  idle, and `send`'s own first `_ready` check passed (otherwise it would have
  queued the message and answered 200). Then
  `POST /v1/agents/{id}/chat/queue/{message_id}/send-now` answered 409
  "resolve the previous chat paste in its CLI before sending again". Same
  result in all three runs since the idle wait.
* **What happened, from the database:** the failed send left the agent's
  `chat-paste` mark behind. In one run its stage was `prepared`, so the
  authorize before `load-buffer`/`paste-buffer` failed. In another it was
  `body`, so the text was already in Claude Code's composer and the authorize
  before Enter failed. The status events show the supervisor going
  idle → processing about half a second after the delivery began. It stayed
  there a few seconds and went back to idle; under autopilot it changes every
  5–15 seconds.
* **Cause (from the evidence and the code; not reproduced in a unit test):**
  * `chat._deliver` holds `agents.delivery_lock` and sets its own `chat-paste`
    mark. But the paths that start a supervisor turn inside the CLI never look
    at that mark: the waiter's wake-up in the Stop hook (`agents.py` ~7054) and
    `flush` (`agents.py` ~4015) check only `db.pane_delivery_holds`, which is
    the pane delivery's own mark. So a turn can start in the middle of a chat
    paste.
  * The next `authorize()` then sees a non-idle agent and aborts, as designed,
    failing closed.
  * psmux makes the window wide. Every authorize-gated write is a psmux round
    trip, and `progress()` calls `agents._pane_input`, which asks psmux twice.
    On the VM the delivery took 0.25–0.6 s before Enter.
  * The leftover mark then makes `_reconcile_chat_paste` refuse every send
    until the person types into the CLI. The queued item stays queued, and
    with the box off the app has no way to show why.
* **Fix:**
  * Make the chat paste a hold the turn-starting paths respect: set it through
    the same mark or check that `pane_delivery_holds` reads, or teach
    `pane_delivery_holds` about `chat-paste`.
  * Take the idle claim (`db.claim_idle`) for the paste, as `_flush_pane`
    does, so authorize checks "still my claim" rather than "still idle".
  * Add a regression test that starts a waiter turn between `paste-buffer` and
    Enter.
* **Task:** `src/brindle/chat.py` (`_deliver`), `src/brindle/agents.py` (the
  Stop hook's waiter wake, `flush`), `src/brindle/db.py`
  (`pane_delivery_holds`), plus `tests/test_chat*.py`.

### 7. Pause doesn't stick: a late prompt-submit hook overwrites it

* **Route:** `POST /v1/sessions/{root}/continue` answered 404 "no paused
  sessions here", right after `POST /v1/sessions/{root}/pause` answered 200.
  The same happened in the last three runs.
* **What happened, from the database:** the status events went `paused` →
  `processing` 0.5 s later, and stayed there until the session's close about
  a minute later. So the pause recorded its status, and then something set it
  back to working. `continue` then found nothing paused (`sessions.paused`).
* **Cause (from the evidence and the code; not reproduced in a unit test):**
  * `agents.pause` records "paused" first, then stops the processes
    (`procs.stop`, grace 2 s) and closes the windows through psmux.
  * On Windows the CLI outlives that record for a while. Of the hook handlers
    in `_handle_hook`, only `prompt-submit` (`agents.py` ~7482) sets
    `processing` without an `only_if`, so a prompt submitted in that gap turns
    a paused agent back into a working one. The Stop hook's `set_status(...,
    "idle")` at ~7556 and ~7580 is just as unguarded.
  * Which prompt it was, I couldn't tell from what survives a run. It may be
    the chat text left in the composer (§6) or a waiter hand-over.
* **Effect:** a paused session on Windows can look running with no window. It
  can't be resumed from the app until it is closed.
* **Fix:** don't let a hook move an agent out of `paused` (or any stopped
  status): `only_if` guards, or a `status NOT IN ('paused', ...)` clause in
  `set_status` for hook writes. Add a regression test that calls `handle_hook`
  with `prompt-submit` for a paused agent and asserts it stays paused.
* **Task:** `src/brindle/agents.py` (`_handle_hook`), maybe `src/brindle/db.py`
  (`set_status`), plus `tests/test_agents*.py`.

### 8. Scratch transfer fails as a "conflict" when a scratch commit is already in the target (not Windows-specific)

* **Route:** `POST /v1/sessions/{root}/transfer` on a scratch session. The
  job failed with `conflict`: "the scratch work conflicts with … in: ?. Resolve
  it … and run `git cherry-pick --continue`".
* **Cause:** the scratch repo had committed a file identical to one in the
  target (the sweep's own `.brindle/config.json`). `scratch.transfer` replays
  the scratch commits with `git cherry-pick --allow-empty root..tip`.
  `--allow-empty` only keeps commits that were empty to begin with. A commit
  that *becomes* empty on the target stops the cherry-pick with "The previous
  cherry-pick is now empty" and no unmerged files. `transfer` reads every
  non-zero exit as a conflict, so it lists `?` and asks the person to resolve
  a conflict that doesn't exist. Reproduced on the Mac with plain git
  (`git cherry-pick --allow-empty` over such a commit exits 1 with no
  `--diff-filter=U` files).
* **The sweep now** keeps that config out of the scratch work
  (`.git/info/exclude`). With that, the transfer job finished `done` on the VM.
* **Fix:** pass `--empty=drop` (or `--keep-redundant-commits`) to the
  cherry-pick, and when it fails with no unmerged files, report git's own
  message instead of "conflicts … in: ?".
* **Task:** `src/brindle/scratch.py` (`transfer`), plus a test in
  `tests/test_scratch*.py` whose scratch commit adds a file already in the
  target.

### 9. Smaller findings

* **The app calls a preflight route the daemon doesn't have.**
  `app/src/api/client.ts:2188`, `settlePreflight`, falls back to
  `POST /providers/{p}/preflight/{item}`, which isn't in the schema. Today every
  trust and consent item the engine sends carries an `action`, so the fallback
  is dead code. Even so, `NewSession.test.tsx` and `SessionScreen.test.tsx`
  expect requests to that path.
  **Task:** `app/src/api/client.ts` plus those tests. Either drop the fallback
  or point it at the item's action.
* **A KB library delete without an account answers 502** (one of the recorded
  failures; not Windows-specific).
  * **Observed:** `DELETE /v1/kb/sources/{id}/library` answers 502 `upstream`
    with "the stored sign-in does not match the backend in use".
  * **Cause:** `pro.analysis_imports._snapshot` raises `AccountChanged` when
    `_pin_identity` finds no stored sign-in at all, the same error as for a
    sign-in to another backend. `routes_actions.unlibrary_kb_source` then maps
    every `RuntimeError` to 502 `upstream`.
  * **Fix:** with no sign-in record, raise a signed-out error in `_snapshot`,
    and answer it as 401 `signed_out` in `unlibrary_kb_source`, as the other
    cloud routes do.
  * **Task:** `src/brindle/pro/analysis_imports.py` (`_snapshot`) and
    `src/brindle/daemon/routes_actions.py` (`unlibrary_kb_source`), plus a test
    calling the route with no sign-in.
* **Practice-run end logs a traceback.** After `DELETE /v1/demo`, the log has
  "couldn't read session …'s branch or goal file for its archive"
  (`autopilot.archive_extras`). Its `git rev-parse` runs with the practice
  repo, already deleted, as its working folder. Windows reports that as
  `NotADirectoryError` (WinError 267). Nothing fails, but the archive lacks the
  branch tip. I haven't checked whether macOS logs the same.
  **Task:** `src/brindle/demo.py` (`discard`) / `src/brindle/autopilot.py`:
  read the archive extras before removing the repo.
* **`brindle daemon stop` exits the daemon at once on Windows** (exit code 1).
  `lifecycle.stop` uses `pidctl.terminate`, which is `TerminateProcess` there.
  This is documented: "Windows: at once, with no pause on its way out". So
  running sessions aren't paused for the next daemon. The restart itself worked.
  A graceful path (a shutdown request over the API, or a named event) would be
  its own task: `src/brindle/daemon/lifecycle.py`, `src/brindle/pidctl.py`.
* **The run's database stays locked for a while after the daemon stops.** The
  agents' processes let go of `brindle.db` some seconds after their panes
  close. The sweep now waits for its temp folder to come free before removing
  it.

## Not bugs (by design)

* **`/v1/jobs*`, `/v1/launch-env` and `/v1/holds` refuse over TCP** with 403
  `verified Unix-socket peer PID is required`. Windows has no peer pid over TCP
  (`daemon/peer.py`, `auth.py` docstring), so the agent-only routes refuse
  there.
* **`POST /v1/terminals/{id}/input` answers 404 for a plain shell tab.**
  `daemon/terminal._running_action`: a shell is typed into in the app, never
  over the API.
* **401/402 on cloud and Pro routes** without an account.
* **4xx answers to the sweep's made-up ids** (`sweep-none`) and stale offers.
* **`transfer` on a session in a real repo answers 400** ("isn't a scratch
  session"); the scratch phase covers the route's real path.

## Product changes in this branch

* `src/brindle/trash.py`, in `_move`: don't call `ctypes.CDLL(None)` outside
  macOS and Linux (task 3), with its regression test.
