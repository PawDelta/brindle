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

The JSON comes from commit 73cdb874, which includes the `trash` fix below, run
on the VM. It covers every route in the schema:

| Outcome | Routes |
|---|---|
| Answered without a 5xx | 272 |
| Failed | 4 |
| Skipped | 18 |
| Not called | 0 |
| **Total** | **294** |

"Answered" includes expected 4xx answers to made-up ids and missing accounts.
The app scan found 264 distinct routes the app calls, and the sweep called all
264 (`summary.app_routes_not_called` is empty). Only one path the app names
matches no route (see §6).

The first run, before the `trash` fix, had a 5th failure:
`POST /v1/workspaces/{id}/remove`.

Every phase ran:

* settings, repos, knowledge
* a session whose supervisor assigns a Haiku worker
* that worker's workspace (diff, sync, review, merge, rewind, remove)
* handover and close
* practice run start and end
* `brindle daemon stop` and a restart

The skipped routes need an outside account, cost money, or write to state the
VM's other brindle runs share:

* the brindle account sign-in, org link and org switch
* GitHub connection and PR posting
* provider sign-in, logout, consent and installs
* engine upgrade
* the Codex hook setup
* sending the active ping

Each is listed in `SKIPPED` with its reason. Cloud-backed routes were called
without an account. They answer 401/402, and that is by design.

## Failures, by root cause (worst first)

### 1. `routes_actions` file-edit helpers use POSIX-only `os` calls

The session's or worker's file view and editor fail on every call.

* **Routes:** `GET/PUT/DELETE /v1/sessions/{root}/file` and
  `GET/PUT/DELETE /v1/workspaces/{id}/file`.
* **Observed:** the GETs answered 500 with
  `AttributeError: module 'os' has no attribute 'O_DIRECTORY'`, raised at
  `routes_actions._edit_dir` (line 829) via `read_edit_target`.
* **PUT and DELETE:** in the sweep they answered 409 busy first, because the
  agent was working. They go through the same `_edit_dir` / `read_edit_target`
  / `_replace` code.
* **Other Windows gaps in the same code:** `_replace` and `commit_edit` also
  use `dir_fd=`, `src_dir_fd`/`dst_dir_fd`, `O_NOFOLLOW`, `O_NONBLOCK` and
  `os.fchmod`. Windows has none of these (on Python 3.12, `os.supports_dir_fd`
  doesn't contain `os.open`; probed on the VM).
* **Fix:** add a Windows branch that walks the path component by component.
  For each component, check it with `os.lstat` / `os.path.realpath` that it is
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
* **Fix:** the same kind of Windows branch as task 1: by path, after a
  no-link check. The two could share a small helper module, e.g.
  `src/brindle/safe_path.py`, used by both.
* **Task:** `src/brindle/attachments.py`, plus its test. If both tasks share
  the helper, do this one after task 1, or do both in one branch.

### 3. Worktree removal: `trash._move` called `ctypes.CDLL(None)` (fixed here)

* **Route:** `POST /v1/workspaces/{id}/remove`.
* **Observed:** 500 with `TypeError: argument of type 'NoneType' is not iterable`
  from `ctypes.CDLL(None)` in `trash._move`, via `git.remove_worktree` →
  `trash.put`.
* **Cause:** Windows has no default C library to load, so the call raised
  before the `TrashUnavailable` fallback that deletes the checkout in place.
* **Effect:** every worker workspace removal and session close that removes
  worktrees failed.
* **Fixed:** a one-line change in this branch.
  `libc = ctypes.CDLL(...) if sys.platform in ("darwin", "linux") else None`
  now sends Windows to that existing fallback. The regression test is
  `tests/test_disk_cleanup.py::test_a_worktree_is_removed_where_the_trash_has_no_exclusive_rename`.
  It fails on base (checked with `brindle baseline`). On the VM's second run
  the route answered 200.
* **Follow-up (not done):** on Windows a removed worktree is deleted, not
  recoverable from the trash. A real Windows trash would need
  `MoveFileExW` without `MOVEFILE_REPLACE_EXISTING`, which is an exclusive
  rename. File: `src/brindle/trash.py` (`_move`).

### 4. Claude Code folder trust silently fails, and leaves a lock behind

* **Route:** `POST /v1/providers/claude/trust`. It answered 422 `not_stored`.
  The same lock is used by `_seed_claude_theme` / `_update_config` at launch.
* **Cause:** `providers._claude_lock` makes `<.claude.json>.lock` with
  `os.mkdir`. It then builds `_ClaudeLock`, whose `__init__` calls
  `os.open(dir, O_RDONLY)`. Windows refuses that with `PermissionError`
  (errno 13; probed on the VM). The error is raised before the `try` that
  releases the lock, so the lock folder stays.
* **Proof:** after the sweep the VM had
  `~\.config\brindle\config\claude\.claude.json.lock` dated from the run. From
  then on, every brindle write to that file, and Claude Code's own writers,
  waits for the lock to go stale. Then brindle takes it over and leaks it again.
* **Effect:** a worker on Windows can stop at Claude Code's "trust this
  folder?" dialog, which `after_launch` only answers for 30 seconds.
* **Lock still there:** I left the lock folder in place on the VM, because
  brindle and Claude Code both take over a stale lock. Remove it by hand if
  wanted.
* **Sweep caveat:** once this is fixed, the sweep's trust call will write a
  trust entry for its temp repo into that shared config file. Point the
  sweep's daemon at a config folder of its own first.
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

### 6. Smaller findings

* **The app calls a preflight route the daemon doesn't have.**
  `app/src/api/client.ts:2188`, `settlePreflight`, falls back to
  `POST /providers/{p}/preflight/{item}`, which isn't in the schema. Today every
  trust and consent item the engine sends carries an `action`, so the fallback
  is dead code. Even so, `NewSession.test.tsx` and `SessionScreen.test.tsx`
  expect requests to that path.
  **Task:** `app/src/api/client.ts` plus those tests. Either drop the fallback
  or point it at the item's action.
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

## Product changes in this branch

* `src/brindle/trash.py`, in `_move`: don't call `ctypes.CDLL(None)` outside
  macOS and Linux (task 3), with its regression test.
