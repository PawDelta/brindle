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
