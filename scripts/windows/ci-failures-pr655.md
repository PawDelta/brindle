# PR 655's two CI failures (run 48308559836)

PR 655 (commits ceeae3ab, 02f9f933, a30946c6, a87a9f80: a daemon whose listener closed exits and is
replaced; trash emptied beside an unreadable process) failed CI run 48308559836 on one test per
platform:

- Linux, job 148319396691: `tests/test_daemon_api.py::test_tcp_daemon_needs_the_token_on_requests_and_as_the_ws_first_frame`,
  `TimeoutError` at line 216 (the client's `s.recv`), from line 251, the WS with the right token.
- Windows, part 8 (artifact `windows-results-8`):
  `tests/test_local_models.py::test_stop_unused_stops_the_server_and_its_runner_when_no_session_uses_it`,
  `procs.Unlisted` from `procs.windows_table` (procs.py:184): PowerShell's `Get-CimInstance Win32_Process`
  listing didn't answer in its 30 s.

Neither was caused by PR 655. The Windows one was a product fault the load exposed, and it's fixed
in the product. The Linux one doesn't touch PR 655's code at all. Its stall couldn't be reproduced or
pinned down, so the test now matches the daemon it stands for, and a repeat will name where it stalled.

## Identified: the TCP daemon test's first WS answer (Linux)

### Evidence

- The test runs none of PR 655's daemon code. It builds its own server (`lifecycle.make_server`,
  `server.serve(sockets=...)`) and never calls `lifecycle.serve`. So the `_watch` that stops a daemon
  whose listener closed doesn't run, and `connection_info` stays `None`, so `startup` never writes the
  "listening" record. `lifecycle.prepare` calls the new `_end_stopped` only when `running()` finds a
  recorded daemon, and the test's brindle home is new and empty. Checked by running the test with
  `_end_stopped`, `_stopped_listening`, `_refuses`, `_stopped_listening_here` and `_watch` each made to
  raise, and every `_write_private` watched for `"listening"`: it passes, and none of them ran.
- The three requests and the wrong-token WS passed. The failing `recv` belongs to the right-token WS.
  The traceback doesn't say whether it was waiting for the 101 or for the first frame after the token.
- No captured log or stderr on the failure. A scratch run that held the feed's first answer for 7 s
  shows what a feed thread stuck past teardown leaves: "Cancel 1 running task(s), timeout graceful
  shutdown exceeded" and "Exception in ASGI application" under Captured stderr. CI has neither. So
  whatever held the answer was over within about 1 s of the client giving up (`SHUTDOWN_GRACE`), or it
  was a wait that a disconnect ends quietly (the guard waiting for the first frame).
- Not reproduced: 300 copies of the test on 36 xdist workers on an 18-core Mac all passed, the slowest
  in 1.6 s (setup included). The 24 runs reported on the Mac also passed.
- History: the 60 most recent failed CI runs on every branch (Dec 6 to Dec 9) show this test failing
  once before, on Windows (run 47945819418, feat/windows-release), and never on Linux before PR 655's run.
- What the server does before that answer, timed here: the guard accepts, reads the token, and the
  events route (`events.events`) starts a thread of its own, opens `DB()` and sends `resnapshot`
  (`since=999999` is past the newest event). In the test that `DB()` is the first one in its brindle
  home, so it builds the whole database: WAL mode, the schema in one transaction, migrations and
  `user_version`, each with a disk sync. That takes 0.03 s on the Mac. The real daemon never does it
  inside that window: `serve` opens `DB()` in `_recover_jobs` before `server.serve`, so the database
  exists before the daemon listens.

### Cause

Not proven. The evidence above rules out PR 655, rules out an exception in the server, and rules out a
thread still stuck in the route after teardown. What's left: within the client's 5 s, either the
first answer's work (on a fresh database, with a disk sync for each step on a busy Linux runner) didn't
finish, or the token frame never reached the guard. The test's window held work that a real daemon's
first answer never does.

### Caused by PR 655

No.

### Fix

`tests/test_daemon_api.py`:

- The test opens its database (`DB()`) before the server listens, as `serve` does. The 5 s now cover
  only what a real daemon's first answer does.
- `_ws_over_tcp` fails by saying what it waited for ("the upgrade (101)" or "the first frame") and
  where every thread of the process was then (`_threads_where`). If it ever fails again, the failure
  shows the stall: in the route's thread (SQLite, the feed), on the server's loop, or nowhere, which
  would mean the frame never arrived.

No limit was raised, and nothing was skipped or listed as a known failure.

### What the next CI run must show

The test passes on all three platforms. If it fails again, the failure names the wait and holds the
thread dump, and that settles the cause. Read it before changing anything else.

## Identified: stopping the Ollama server brindle started, on Windows

### Evidence

- The failing call (from `tests__test_local_models.py.log` in `windows-results-8`):
  `fake_serve` → `serve._is_ollama_serve(p.pid)` → `procs.table()` → `_read_table` → `windows_table()`:
  `subprocess.TimeoutExpired ... timed out after 30.0 seconds` on `powershell -NoProfile -NonInteractive -Command "... Get-CimInstance Win32_Process ..."`,
  raised as `procs.Unlisted`. It was the test's first listing of every process. The other nine tests in
  the file passed in that run.
- PR 655's procs.py change (a87a9f80) touches only `_windows_cwds`: a process whose folder can't be read
  is left out and logged instead of raising `Refused`. That path reads folders through `wincwd`
  (WTSEnumerateProcessesExW and process memory), never PowerShell. It's reached only from `procs.cwds`,
  which nothing in this test calls. `table`, `_read_table` and `windows_table` are as on main, and PR 655
  changed nothing that calls them. So PR 655 didn't change how often the table is listed.
- On Windows the test listed every process on the machine at least four times, each through a new
  PowerShell and a WMI query: once in the fixture's wait, once in `stop_unused` (`_is_ollama_serve`),
  once in `_stop_group`, and once or more in `_group_gone`'s polling. WMI is one service for the whole
  machine, shared with every other test process on the runner.
- The product does the same in the daemon: `stop_unused` (run when a session pauses or ends) lists
  every process twice to stop one process whose pid and birth it already has. Faced with a list that
  doesn't come, it rightly stops nothing (`procs.Unlisted`, "asking again is safe"). But on a busy
  Windows machine the server and the model it holds in memory stay up for as long as WMI stays slow.

### Cause

A product design that the load exposed. To tell and stop the one server it started, `serve` asked
Windows for every process with its command line through PowerShell and CIM. The machine-wide query
can take longer than its 30 s limit on a loaded machine. Native calls for that one process were
already in the code: `pidctl.windows_began` (its birth, GetProcessTimes), `pidctl.windows_program` (its
program, read through the same handle), and `pidctl.windows_end` (a birth-checked end of a process and
everything it started, found by Windows' own toolhelp snapshot). `tmux.py` already ends a pane this way.

### Caused by PR 655

No.

### Fix

- `pidctl.windows_command_line(pid)`: the process's birth and its command line, read through one
  `PROCESS_QUERY_LIMITED_INFORMATION` handle with `NtQueryInformationProcess(ProcessCommandLineInformation)`
  (Windows 8.1 and later). It takes milliseconds, the same handle as `windows_program`, and no PowerShell.
- `serve._is_ollama_serve` reads that one command line on Windows. A process that has gone isn't
  ollama serve.
- `serve._stop_group` ends the server and its runners on Windows with
  `pidctl.windows_end({pid: birth}, listed=())`: only if the pid is still the process born at the
  recorded birth, together with all it started.
- `stop_unused` no longer catches `procs.Unlisted`, as nothing it calls lists processes any more.
- The test: `fake_serve` drops `real_process_table`, so conftest's `process_table` keeps the machine's
  process list faked. If a Windows path went back to the listing, it would see no processes and fail
  every time, not now and then. `_group_gone` checks the server's tree on Windows with
  `pidctl._windows_parents` (the toolhelp snapshot), not `procs.table()`.
- Regression test: `test_stop_unused_on_windows_stops_the_server_when_the_process_list_does_not_answer`
  runs the real `stop_unused` with `pidctl.WINDOWS` on, `procs.windows_table` and `procs.table` raising
  `Unlisted` as on the runner, and Windows' own calls faked at the Win32 boundary. On base it fails
  (`assert 0 == 1`: nothing stopped). Shown with
  `brindle baseline -- uv run pytest tests/test_local_models.py::test_stop_unused_on_windows_stops_the_server_when_the_process_list_does_not_answer`
  ("fails on base"). It passes with the fix.

Should this test list the machine's real processes at all? It must start and stop real processes,
because that is what it proves. It no longer reads the list of every process, and with the list faked
it can't come to depend on it again.

Is one PowerShell listing per call the right product design? Not for a question about one known
process: those now use native calls. Where brindle really needs every process with its command line
(`cull`, `procs.stop_panes`, `session_terminals`, `disk.live_in`, `doctor`), `procs.table` still lists
through PowerShell, which `table()` shares between callers who ask at the same moment. The cheaper
listing is already in the parts: `pidctl._windows_parents` (the toolhelp snapshot: every pid and its
parent, in milliseconds), plus `windows_command_line` and GetProcessTimes for each process. Rebuilding
`procs.windows_table` on those would take PowerShell and WMI out of every Windows sweep. That is left
for its own change, with a run on a Windows machine. Nothing in it needs the files other sessions hold.

### What the next CI run must show

`test_local_models.py` passes in its Windows part with no PowerShell call: the process list is faked,
so a pass means the native path was used. The new regression test passes on every platform. If
`windows_command_line` fails on the runner, the e2e test fails every time (`assert 0 == 1` or the
fixture finding no ollama). That would be a deterministic signal, and the first real-Windows check of
the new ctypes call, which this change couldn't run on a Windows machine.

## The pattern on main

main's last 12 CI runs failed 5 times:

| Run | Platform | Test | How |
|---|---|---|---|
| 48222124533 | Windows | `test_active_ping.py::test_cli_first_run_and_app_each_ping_once_a_day_with_v2_fields_including_since` | the pings came in another order or number than the test expects (a CLI ping before the app's) |
| 48191251966 | Windows | `test_supervisor_restart_scale.py::test_large_seed_keeps_current_work_before_completed_history` | hung: no progress before the triage's stall deadline (the file's other tests passed) |
| 48191227110 | Windows | the same test | the same |
| 47945721166 | Linux | `test_prompt_answer.py::test_unrecognized_startup_prompt[...]` | `assert 2 == 1`: a thread race (a second notice) |
| 47897876440 | macOS | `test_daemon_actions.py::test_routing_put_writes_its_scope[repo]` | 10.8 s, past the 10 s limit on a test's call |

They weren't investigated here. Each depends on wall-clock time or on real machine state while sharing
a loaded runner: an order of events decided by thread timing, a budget measured in seconds, a
machine-wide service. Both of PR 655's failures fit: Windows waited on WMI, a service for the whole
machine, and Linux waited 5 s of wall-clock time on a real socket and real threads.

What would remove the class:

- Tests never read machine-wide state. conftest's `process_table` already fakes the process list
  (c2dd9eef). A test about one process reaches it through that process's own handle, as this change does.
- The product reads none through PowerShell either (`procs.windows_table` rebuilt on native calls,
  above), so even a test that opts in costs milliseconds.
- Waits and orders are driven by events or a fake clock, never by wall-clock windows. A limit in
  seconds is only a guard against hangs, set where load can't reach it, never a pass condition.

## PR 655's review: two more faults in its own change

Both were found in review of PR 655, both were real, and each is fixed in its own commit.

### A kept trash entry counted toward the size cap

`trash.retain` keeps an entry that a process is in, or whose rename Windows refuses. Before PR 655 no
entry was ever kept. But `total` was only reduced for an entry that was deleted. So when the kept
entries alone held the trash over `cap`, every other entry was deleted, oldest first, down to one
trashed moments ago, and deleting them couldn't free the kept entry's space anyway.

Fix: a kept entry's size leaves the total the cap is checked against. Regression test:
`tests/test_trash_retain.py::test_a_kept_entry_no_longer_counts_toward_the_size_cap`. On base
(`brindle baseline`) it gives `['older', 'newer']`, where `['older']` is right.

### A process left out of the listing, in a subfolder, didn't stop teardown

PR 655 leaves a process whose folder can't be read (an elevated terminal's) out of the Windows
listing. It relies on two checks instead: `disk.live_in` asks `wincwd.held` last, and Windows refuses
the rename that every Windows removal starts with. `wincwd.held(path)` opens only `path` itself with
DELETE access and no sharing. A process whose current folder is a subfolder holds a handle on that
subfolder, so `held` of the worktree answers False. The rename still fails, but these callers stop work
before they rename:

- `workspaces.remove`: stops the agents, runs teardown and services down, kills the session, and only
  then does `git.remove_worktree` (rename first on Windows) get refused. The row and folder stay.
- `sessions.prune_scratch`: forgets the paused sessions, kills the session, then `_moved_aside` is
  refused.
- `workspaces.create`'s repair path: kills the session, then removes the worktree.

The pool sweep, `disk.clean` of an unowned tree and `trash.retain` stop nothing before the rename, so
the refusal alone keeps a held folder whole there.

Main's rule before PR 655 (any unreadable process means every worktree is in use) is not the fix:
commit a87a9f80 says it is why nothing was ever removed on a machine with an elevated terminal open.

Fix:

- `procs.cwds` on Windows answers a `procs.Listing`. Its `unread` holds the pids of this user's
  processes it left out because their folder can't be read (not those `live_check_ignore` excuses).
- `disk.live_in(..., stops_work=True)`, for the three callers above: when `unread` isn't empty, the
  last check (`_held_below`) asks `wincwd.held` of every folder at or under the worktree. It skips only
  a folder that a process the removal ends has as its own, and none by name. It doesn't follow links
  or junctions. A folder it can't list, or can't ask about, is an OSError, so the worktree is kept:
  a failed walk never answers "free".
- The walk is the last check right before the first step that stops work. In `workspaces.remove`, the
  guard now runs before `in_use`, so `in_use` comes immediately before `stop_them()` and again
  immediately before the session is killed. In `prune_scratch`, both checks walk: the first comes right
  before the paused sessions are forgotten, the second right before the session is killed. In the
  repair path, it comes right before the session is killed.
- Regression test, `tests/test_workspaces.py::test_on_windows_a_process_left_out_of_the_listing_in_a_subfolder_keeps_the_workspace_before_anything_stops`:
  - `[True]`: one unreadable process is left out of the listing and a subfolder is held. The real
    `workspaces.remove` stops no agent, kills no session and keeps the row and the folder. It fails on
    base ("DID NOT RAISE WorkspaceError").
  - `[False]`: the same listing with nothing held. The removal goes ahead.
  - `wincwd.API` is faked; no Windows call is made.

Cost: one CreateFileW and CloseHandle per folder, and a directory listing per folder. It is paid only
on Windows, only while the listing leaves a process out, and only by these three callers. Measured on
the Mac (`os.scandir` alone, no CreateFileW there): this repo's worktree, with its `.venv` and
`app/node_modules`, has 1,744 folders and lists in 0.15 s. Opening a folder on NTFS takes some tens of
microseconds, more with an antivirus scanning, so at about 50 µs that worktree adds about 0.1 s. A
JavaScript project with a full `node_modules` of 30,000 folders would add 1.5 s or so, and more on a
cold disk. That wasn't measured on Windows.

What the next CI run must show: both rows pass on every platform, and the trash test passes.
