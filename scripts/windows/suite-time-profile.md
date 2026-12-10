# Why the Python suite costs about 5x more compute on Windows

Investigation only: no product code, tests or CI changed. The tool is
`scripts/windows/profile_suite_time.py` (stdlib only, runs on every platform); its docstring gives the
commands. Raw outputs and VM logs are not committed.

What was known from one CI run: Windows spends about 129 min of test-file time on the suite (443 files,
one pytest process per file through `scripts/windows/known_failures.py run`, two at a time on each of 12
runners): about 61 min inside test bodies (call phase), about 60 min in pytest outside them (imports,
collection, fixture setup and teardown) and about 7 min of bare process start. Linux runs the same suite
in about 5 min wall on one runner with `-n auto`.

Sample: the six slowest Windows files (`test_daemon_actions`, `test_sessions`, `test_pipeline`,
`test_active_ping`, `test_disk_cleanup`, `test_permission_providers`) and six small ones
(`test_silent_wake`, `test_share_people_search`, `test_permission_substitution`,
`test_load_speed_pages`, `test_peer`, `test_conflict_resolve`).

## Measured

In one line: the same 12 files cost **5.0x the wall time and 5.5x the CPU** on the Windows VM as on the
Mac (1,022 s against 204 s of file time; 904 against 163 CPU seconds), the same ratio CI shows. About
**60% of that gap is starting processes** (git, Git's `sh.exe`, psmux), 8% is SQLite flushing its log
to disk on every commit, a few percent each are template copies, pytest's temp cleanup and per-process
start-up, and the rest (about a quarter) is Python itself running slower. One process per file is
**not** the main cause: on the VM, one process per file and one xdist run with the same two workers
took the same wall and CPU time within 2%.

### Machines and how far each can stand for CI

| | Mac | Windows VM | windows-latest CI runner |
|---|---|---|---|
| CPU | Apple silicon, 18 cores | 4 vCPUs of the same Mac (UTM), Windows 11 ARM64 | x64, 4 vCPUs |
| Python | 3.13 arm64, native | 3.12 **x86_64 under emulation** (Prism) | 3.12 x64, native |
| git | Apple's git, its real binary | Git for Windows **ARM64** (`clangarm64`), started through `Git\cmd\git.exe` | Git for Windows x64 (`mingw64`), through `Git\cmd\git.exe` |
| multiplexer | tmux | psmux 3.4.0 | psmux 3.4.0 |
| antivirus | none in the path of these files | Defender real-time **on**, no exclusions | Defender as the image ships it (not checked here) |
| load during the runs | **heavy and drifting**: load average 9 to 34 from other agents' work | the person's own work beside mine: 64–82% of the 4 cores busy in all, 1.1–2.2 cores of it not mine | dedicated |

Load is recorded beside each measurement below. The two machines also share hardware (the VM runs on
the Mac), so no Mac measurement ran while a VM measurement did.

- Absolute Windows times on the VM cannot stand for CI: every Python instruction is emulated, while
  git and psmux run natively. Python-bound work (imports, collection, pytest's bookkeeping, brindle's
  code in test bodies) is slowed by the emulation on top of being on Windows; process starts and disk
  flushes are not. So the VM overstates the Python-bound causes (per-process start-up, "the rest") and
  is a fair proxy for the process and disk ones.
- Ratios between two ways of running the same files on the same machine (one process per file against
  shared workers, with against without bytecode) carry over better: both sides pay the same emulation.
- Counts carry over exactly: how many processes a file starts, of which programs, how many folders it
  copies and removes, how many SQLite statements it runs. They are properties of the tests.
- The Mac's seconds drift with its load (the same per-file run took 380 s at load 23–27 and 204 s at
  load 13–22); the Mac figures used for ratios below are from the lightest-load run.

### The person's question first: one process per file against shared workers

(a) one pytest process per file, two at a time, as the test-windows job runs; (b) one pytest run over the
same 12 files under xdist with two workers. Wall and CPU of everything each side started (on Windows a
Job Object counts every descendant; on the Mac the reaped children's rusage). Repeats alternate which
side runs first.

| | (a) one process per file | (b) one xdist run, `-n 2` | load (a) / (b) |
|---|---|---|---|
| VM, repeat 1 (a first) | 474.7 s wall, 806 s CPU | 476.0 s wall, 794 s CPU | 80% busy, 1.5 cores not mine / 82%, 1.6 |
| VM, repeat 2 (b first) | 788.5 s wall, 1,090 s CPU (**noisy**) | 492.0 s wall, 806 s CPU | 83%, 1.9 / 81%, 1.6 |
| Mac, repeat 1 (a first) | 214 s wall, 230 s CPU | 96 s wall, 154 s CPU | load average 27→17 / 17→9 |
| Mac, repeat 2 (b first) | 208 s wall, 245 s CPU | 99 s wall, 156 s CPU | 11→15 / 9→11 |
| Mac, earlier session | 99 / 257 / 398 s wall | 129 / 180 / 256 s wall | whichever side had the lighter load won |

- **On the VM the two are the same** when their load matched (repeat 1: within 0.3% wall, 1.5% CPU).
  In repeat 2 the person's work picked up during the per-file side: every file was slower, the small
  ones 3–8x (`test_peer` 2.7 s → 21.7 s), so that row is load, not mode.
- **On the Mac shared workers looked twice as fast** in this session, but the same per-file run with the
  profiler took 103 s wall and 163 s CPU at load 13–22, the same as the xdist side here, and an earlier
  session reversed the result. The Mac cannot settle it at the load it was under.
- Why the VM shows no gain on this sample: shared workers save each extra process's interpreter start,
  conftest import, session fixtures, temp cleanup and exit, but **every xdist worker collects every
  file**, and on the VM collection is the largest of those (15 s of the 12 files' 31 s of start-up).
  Twelve processes against two workers that each collect all twelve files come out even.

What a pytest process costs before and after its tests (seconds; from the per-file run):

| | Mac | VM |
|---|---|---|
| interpreter start, conftest import (brindle), pytest start-up | 0.14–0.38 | 0.45–1.26 |
| collection (the test modules' imports) | 0.03–1.74 | 0.13–3.25 |
| first test's setup (session fixtures: `repo` template, claude stub) | 0.14–0.72 | 0.61–3.69 |
| removing older runs' temp trees at session end | 0–1.0 | 0–4.8 |
| exit | 0.1–1.2 | 0.1–2.4 |
| all of it, typical small file | about 1 s | about 3 s |

Over the whole suite (443 files) that is about 443 × 2 s ≈ 15 min more compute on the VM than on the Mac,
about a tenth of CI's 129 min; on x64 CI, where Python is not emulated, less. That is the most shared
workers can save, minus the collection each extra worker repeats.

Bytecode (`pytest --collect-only` of `test_conflict_resolve`, 5 runs each, medians):

| | no .pyc for src, tests, site-packages | with .pyc | cost of compiling |
|---|---|---|---|
| Mac | 1.86 s wall, 1.81 s CPU (earlier, loaded: 3.71 / 2.58) | 0.84 s wall, 0.81 s CPU | 1.0 s CPU per process |
| VM | 4.16 s wall, 4.00 s CPU | 1.99 s wall, 1.81 s CPU | 2.2 s CPU per process |

(VM load during the bytecode runs: 60% of its 4 cores busy, about 1.5 cores of it not mine. The ratio,
about 2x on both machines, is the number to take.)

The first process that imports a module writes its .pyc (src/brindle is installed editable, the venv's
site-packages are writable, pytest caches its rewritten test modules too), so on CI every process after
the first finds them. Compiling is paid by the first two processes on each runner, not by 443: about
12 runners × 2 × 2 s, under a minute in all. `uv sync --compile-bytecode` would save only that. The
import cost that remains with .pyc present (executing brindle's modules: 1.8 s CPU for this collection
on the VM) is only removed by not starting a new interpreter per file, and is mostly emulation on the VM.

### Per phase, Mac against Windows

The 12-file run, two files at a time, under the profiler. Seconds summed over the files. Mac: load
average 13→22 (its lightest run). VM: 74% of the cores busy, 1.2 cores of it not mine. The VM's first
run of the same files (load 71%, 1.1 cores not mine) took 891 s wall and 795 s CPU: the run-to-run
spread on the VM is about 15%.

| phase | Mac | VM | VM / Mac |
|---|---|---|---|
| process start to pytest loading the plugin | 1.3 | 4.7 | 3.6 |
| conftest import and pytest start-up | 1.1 | 3.4 | 3.1 |
| collection | 3.9 | 15.3 | 3.9 |
| setup (fixtures) | 39.0 | 167.1 | 4.3 |
| call (test bodies) | 147.4 | 795.5 | 5.4 |
| teardown | 2.3 | 14.5 | 6.3 |
| between tests | 0.4 | 0.8 | |
| session end (session fixtures, temp cleanup) | 4.1 | 13.5 | 3.3 |
| exit | 4.4 | 7.5 | 1.7 |
| **file wall** | **203.9** | **1,022.1** | **5.0** |
| file CPU (every process the file started) | 163.4 | 903.5 | 5.5 |
| OS processes the files started | | 20,952 | |

Per file (wall seconds, Mac / VM): daemon_actions 56.6 / 311.1, disk_cleanup 46.9 / 178.8, sessions
21.1 / 179.3, pipeline 22.7 / 143.7, permission_providers 22.5 / 92.5, active_ping 21.5 / 86.5; the six
small files 0.7–3.5 / 2.0–9.2.

### Where the time goes: launches, SQLite, folders

Over the 12 files, same two runs. "Seconds" for a launch is from `Popen` until the process was reaped
(what the test waited for); for SQLite, inside brindle's `execute`/`executemany`/`executescript`/`commit`.

| | count | Mac seconds | VM seconds | VM per item | Mac per item | VM − Mac |
|---|---|---|---|---|---|---|
| git | 7,306 Mac / 6,798 VM | 88.7 | 396.1 | 58 ms | 12 ms | **+307 s** |
| `sh` lines (conftest `sh()`; Git's `sh.exe` then git on Windows) | 513 | (in git) ≈6 | 115.7 | 210 ms | 12 ms | **+109 s** |
| tmux / psmux | 1,921 / 2,470 | 10.8 | 103.7 | 42 ms | 5.6 ms | **+93 s** |
| SQLite statements | 115,989 / 114,490 | 19.0 | 81.7 | 0.71 ms | 0.16 ms | **+63 s** |
| `shutil.copytree` (the `repo` and workspace templates) | 1,128 / 1,102 | 11.5 | 33.3 | 30 ms | 10 ms | +22 s |
| pytest removing older runs' temp trees | 11 / 12 | 4.1 | 13.1 | | | +9 s |
| per-process start, conftest, collection, exit | 12 | 10.7 | 30.9 | | | +20 s |
| everything else (Python running brindle and the tests) | | | | | | ≈ +195 s |
| **all** | | **203.9** | **1,022.1** | | | **+818 s** |

(On the Mac `sh()` runs the git line through `/bin/sh` and was counted as git; the VM counts 513 fewer
gits and 513 `sh` launches. Launch seconds are wall time the test waited, so they also include the
Python-side work of `communicate`, which on Windows runs two reader threads per call.)

On Windows one `subprocess.Popen` became 3.1 OS processes on average (20,952 in the Job Objects for
about 9,800 launches): `Git\cmd\git.exe` starts the real git, the venv's `python.exe` starts the base
interpreter, and console programs get a `conhost.exe`.

### Single operations (`micro`, medians of 20; milliseconds)

| operation | Mac | VM | VM / Mac |
|---|---|---|---|
| `python -c pass` (VM: the venv's `python.exe` launcher, then the emulated interpreter) | 21.7 | 54.3 | 2.5 |
| `python -c "import pytest"` | 124 | 258 | 2.1 |
| `python -c "import brindle.cli"` | 211 | 401 | 1.9 |
| `uv run --no-sync python -c pass` | 38 | 92 | 2.4 |
| `git --version` as tests start it (VM: through `Git\cmd\git.exe`) | 14.0–21.0 | 38.0 | 1.8–2.7 |
| `git --version`, VM: git's own binary, no `Git\cmd` launcher | | 25.4 | |
| `git init` in a fresh folder | 24.3–25.9 | 51.6 | 2.0 |
| `git status` (20-file repo) | 14.9–22.6 | 37.9 | 1.7–2.5 |
| `tmux -V` / `psmux -V` | 5.6–6.4 | 17.5 | 2.7–3.1 |
| copy a small git repo (46 files) | 11.8–13.7 | 17.0 | 1.2–1.4 |
| remove that copy as pytest does (chmod read-only files) | 4.4–4.9 | 2.6 | 0.6 |
| 1,000 small files written and removed | 163–184 | 154 | 0.9 |
| SQLite, WAL, one insert per transaction, `synchronous=FULL` (brindle's setting: SQLite's default) | 0.07 | 2.16 | **30** |
| the same, `synchronous=NORMAL` | 0.01 | 0.03 | 3 |

Two Mac runs (loaded, load average about 26) give the Mac ranges; the VM column is its first, quieter
run (its second, under the person's heavier work, was 1.5–4x slower on every line, SQLite's ratio
FULL : NORMAL stayed about 70 : 1).

What this says: **making and removing files is not where Windows loses** in isolation (the same speed on
both, Defender included). **Starting a process is** (2–3x per start, and `Git\cmd`'s launcher adds half
again to every git run: 38 against 25 ms), and so is **every SQLite commit**, which with
`synchronous=FULL` flushes the log to disk: nearly free on macOS, about 2 ms on Windows.

### The cProfile of `test_pipeline`, Mac against VM

| | Mac (29 s profiled) | VM (413 s profiled; 144 s unprofiled) |
|---|---|---|
| under `brindle.git.run_env` (1,593 / 1,688 calls) | 17.4 s | 207.0 s |
| `workspaces.create` (47 calls: git worktree add and its hooks) | 10.4 s | 142.8 s |
| creating processes (`fork_exec` / `_winapi.CreateProcess`, about 1,830 / 1,945) | 3.2 s (1.7 ms each) | 19.3 s (9.9 ms each) |
| SQLite `execute` (12,697 calls) | 1.4 s | 42.1 s |
| `sh()` in tests (64 lines) | | 51.9 s |
| reader threads for `communicate` (1,943 started on Windows) | none (one `poll` loop) | 7.5 s starting them |
| brindle's Windows file-permission code (`private_file._windows_*`) | none | about 8 s |
| `nt.mkdir` / `posix.mkdir` (2,850 calls) | 0.2 s | 6.4 s |

The profiler inflates Python-level time several times over under emulation; the C-level lines
(process creation, SQLite, mkdir) are not inflated and show the same story as the run.

### Who launches git

`profile_suite_time.py sites <run.json>` names, for every launch, the innermost test-side frame (fixture,
helper or test body, past conftest's Popen guard and `sh()`) and the innermost brindle frame (past
`brindle.spawn` and `git.run`/`out`/`ok`). Counts below are from the Mac run; the VM's attribution
gives the same sites within a few percent. Of 7,317 git launches in the sample, 930 are in fixture
setup and 6,387 in test bodies; 513 go through conftest's `sh()`.

In fixtures (930):

| launches | fixture | what runs git | could be a copied, prepared state instead |
|---|---|---|---|
| 405 | `test_daemon_actions.py::world` | `workspaces.adopt_root` (toplevel, main_repo_root, get_base: 3 per test) | yes: insert the root workspace row directly (path, branch `main`, base `main` are known), or snapshot the db row with the repo |
| 204 | `test_sessions.py::root` | `workspaces.adopt_root`, as above | yes, as above |
| 84 + 56 via `sh()` | `test_daemon_actions.py::lead` | `adopt_root` on a fresh repo it builds with `sh("git init ... commit")` | yes: build that repo once per process with `git_snapshots.restore_or_build` |
| 70 | `conftest._build_repo` (`_repo_template`) | git init, commit, push: 7 per pytest process | already a template; paid once per process, so 443 times per CI run (3,100 git runs): shared workers remove it |
| 51 | `read`, `boss`, `build`, `workspace_template._build` | adopt_root, install_attribution_hook, worktree add | partly (adopt_root rows) |

So about 700 of the 930 fixture launches (`adopt_root` in four fixtures) could go; that is 10% of the
sample's git launches.

In test bodies (6,387), by the brindle function that ran git:

| launches | brindle function | note |
|---|---|---|
| 500 | `git.main_repo_root` | the same answer for a repo every time |
| 473 | `git.install_attribution_hook` | 2–3 config reads each, on every worktree operation |
| 404 | `git.list_worktrees` | |
| 387 | `git.dirty_files` | |
| 370 | `git.toplevel` | the same answer for a path every time |
| 335 | `git.missing_identity` | reads user.name/user.email, the same answer for a repo |
| 325 | `trash.put` | test_disk_cleanup |
| 301 | `git.get_base` | |
| 276 | `gates.head` | |
| 695 | directly from tests (`sh()` lines, test helpers) | 443 of them `sh()` lines in test_daemon_actions / test_disk_cleanup / test_pipeline helpers (`_commit`, `_worktree`, `_reported`) |

Most of these are the product doing what the tests test, so they stay unless the product caches.

### pytest's temp-folder cleanup, quantified

Each pytest process makes `<temp>/pytest-of-<user>/pytest-N` and, when it ends, removes every older
`pytest-N` but the newest three (`_pytest.tmpdir`, keep = 3, run from `pytest_sessionfinish`). With one
process per file, every file's tree is deleted again by a later process, inside the timed run. What the
sample's files leave:

| file | entries (files + folders) left in its pytest-N |
|---|---|
| test_daemon_actions | 19,840 |
| test_permission_providers | 15,929 |
| test_disk_cleanup | 11,115 |
| test_sessions | 8,069 |
| test_pipeline | 7,777 |
| test_active_ping | 5,851 |
| the six small files | 120 to 716 each |
| all 12 | 70,375 |

Deleting them cost 13.1 s on the VM (0.19 ms an entry; git's read-only object files take pytest's error
path: fail, chmod, delete again) and 4.1 s on the Mac at light load (32 s at heavy load). That is 1.3%
of the VM's file time; over the suite, about 1.7 min of CI's 129. Of a `repo` copy's 93 entries, 32
are git's sample hooks, `description` and `info/exclude`.

Setting that avoids it: give each pytest process its own `--basetemp` (for example
`--basetemp=%RUNNER_TEMP%\pt\<n>`). pytest then removes only that folder if it already exists, keeps no
numbered folders and cleans nothing of other runs; an ephemeral runner needs no cleanup. Shared workers
also avoid most of it (one tree per run, removed by the next run). (`tmp_path_retention_count = 0` would
delete more, not less.)

### Ranked causes

Shares are of the gap measured on the sample (818 s of the VM's 1,022 s; see "Where the time goes"),
largest first. Savings are on the VM's figures for the sample and, scaled by the same share, for CI's
gap (129 min of Windows file time against about a fifth of that elsewhere: about 103 min); on x64 CI
the process and disk savings should hold, the Python-bound ones shrink.

1. **git launches: 38% of the gap (+307 s).** 6,800 git runs in the sample at 58 ms each on the VM
   against 12 ms on the Mac; each is three OS processes (`Git\cmd\git.exe`, the real git, `conhost`).
   - Fix A: run git's own binary (`Git\mingw64\bin\git.exe` or `clangarm64`, found once from
     `git --exec-path`) instead of the `Git\cmd` launcher, in brindle and in the tests. Micro: 38 → 25 ms,
     one process fewer per run. Expected saving: 6,800 × 13 ms ≈ 90 s, 11% of the gap (≈ 11 min of CI).
   - Fix B: in tests, insert the root workspace row instead of `workspaces.adopt_root` in four fixtures
     (`world`, `root`, `lead`, `boss`): about 700 git runs, ≈ 40 s, 5% (≈ 5 min of CI).
   - Fix C (product, every platform): memoize `main_repo_root`, `toplevel` and `missing_identity` per
     path within one call into brindle: about 1,200 runs (19% of the test-body git runs), ≈ 70 s, 8%.
2. **Git's `sh.exe` for test shell lines: 13% (+109 s).** conftest's `sh()` runs each line through
   `sh.exe -c` on Windows: 210 ms a line on the VM, of which the git it runs is about 58 ms.
   - Fix: run the git commands of `sh("git ...")` lines as git directly (a helper that splits on `&&`),
     and build the commit/worktree layouts the helpers make (`_commit`, `_worktree`, `_reported`, `lead`)
     once per process with `git_snapshots.restore_or_build`. Expected saving: 513 × ~150 ms ≈ 75 s, 9%
     (≈ 9 min of CI).
3. **psmux launches: 11% (+93 s).** 2,470 runs at 42 ms against tmux's 5.6 ms, mostly
   `test_sessions` (1,934).
   - Fix: send psmux commands in one launch where a test or brindle issues several in a row (tmux-style
     `;` sequences, if psmux keeps tmux's syntax for them), or stub psmux in tests that check only the
     command line. Expected saving: about half the launches, ≈ 45 s, 5% (≈ 5 min of CI).
4. **SQLite commits flush to disk: 8% (+63 s).** 114,000 statements; brindle's database runs in WAL mode
   with SQLite's default `synchronous=FULL` and autocommit, so every write flushes the log:
   0.07 ms on the Mac, 2.2 ms on the VM. Each test also creates a fresh database (`executescript` of the
   schema), the 48 s of SQLite in setup on the VM.
   - Fix (product): `PRAGMA synchronous=NORMAL` with WAL, SQLite's recommended pairing: no corruption
     risk, only the last commits can be lost on a power cut. Or, tests only: a conftest fixture that sets
     it on brindle's connections. Micro: 2.16 → 0.03 ms per commit. Expected saving: most of the 63 s,
     7% (≈ 7 min of CI). A schema snapshot copied per test (like `repo`) would also cut the setup part.
5. **Per-process fixed cost: 2.5% of the sample's gap (+20 s), about a tenth over the full suite.**
   About 3 s per process on the VM against 1 s on the Mac (interpreter start through the venv launcher,
   brindle's import, collection, session fixtures, exit). The sample has 12 processes; the suite has 443,
   so this weighs more there: about 443 × 2 s ≈ 15 min of the VM's compute.
   - Fix: shared workers (the other worker's branch). Measured on the VM sample: no gain, because each
     worker collects every file; over the suite the saving is about (interpreter start + conftest +
     session fixtures + cleanup + exit) × (443 − workers) − collection × (workers − 1): ≈ 2 s × 440 ≈
     15 min on the VM, less on x64 CI. Bytecode is already cached after the first process: not a fix.
6. **Template copies: 3% (+22 s).** 1,100 `copytree` calls at 30 ms against 10 ms.
   - Fix: build the template repos with `git init --template=` (no sample hooks: a third of each copy's
     entries) so fewer files are copied, scanned and removed. Expected saving: about a third, ≈ 7 s, 1%.
7. **pytest's temp cleanup: 1% (+9 s).** See above. Fix: a per-process `--basetemp`. Expected saving:
   all of it, ≈ 13 s on the VM, ≈ 1.7 min of CI.
8. **Everything else: about 24% (≈ +195 s).** Python running brindle and the tests: on the VM inflated
   by emulation, so on x64 CI this share should be much smaller. Within it the profile shows brindle's
   Windows file-permission code (about 8 s in `test_pipeline` alone), two reader threads per
   `communicate` call, and slower `mkdir` and file copies inside repos than the micro shows in an empty
   temp folder (likely Defender scanning git folders). Fix: CI only, put the checkout, `%TEMP%` and the
   venv under a Defender exclusion (`Add-MpPreference -ExclusionPath`) or a Dev Drive; not measured
   (the VM's system settings were out of bounds), expected to cut into causes 1–4 and 6 as well.

Fixes 1A, 1B, 2, 3, 4 and 7 together: about 40% of the gap on the sample, roughly 40 min of CI compute.

## Inferred, not measured

- That the CI runner's per-launch and per-commit costs are close to the VM's: the VM's git and psmux are
  native ARM64 and its disk flushes are real, so these are a fair proxy; its Python-bound phases are not
  (emulated), so causes 5 and 8 are overstated here.
- That the 5.0x on the VM matching CI's 5x is partly coincidence: the VM adds emulation to Python, CI
  runs native x64 on slower cores than this Mac's.
- How the runner's Defender and disk compare with the VM's: not checked on a runner. A Defender
  exclusion's saving was not measured.
- The CI-minute savings scale the sample's shares to 129 min; the sample is weighted to the slowest
  files, which are the launch-heavy ones, so launch-related savings may be smaller over the whole suite
  and the per-process one larger (it is computed for the suite separately).
- The Mac-side modes comparison: noise-dominated at the Mac's load; the VM's matched-load repeat is the
  result.
