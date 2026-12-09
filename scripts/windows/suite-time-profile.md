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

PENDING-VM marks a Windows number that was not measured yet: the person needed the VM back part-way
through the Windows run (4 of 12 files had finished; the run was stopped and its processes ended).

### Machines and how far each can stand for CI

| | Mac | Windows VM | windows-latest CI runner |
|---|---|---|---|
| CPU | Apple silicon, 18 cores | 4 vCPUs of the same Mac (UTM), Windows 11 ARM64 | x64, 4 vCPUs |
| Python | 3.13 arm64, native | 3.12 **x86_64 under emulation** (Prism) | 3.12 x64, native |
| git | Apple's git through the tests' launcher (no xcrun shim) | Git for Windows **ARM64** (`clangarm64`), started through `Git\cmd\git.exe` | Git for Windows x64 (`mingw64`), through `Git\cmd\git.exe` |
| multiplexer | tmux | psmux 3.4.0 | psmux 3.4.0 |
| antivirus | none in the path of these files | Defender real-time **on**, no exclusions (MsMpEng was the VM's top CPU user) | Defender as the image ships it (not checked here) |
| load during the runs | **heavy and drifting**: load average 7 to 34 from other agents' work | the person's own brindle session and another worker's tests ran beside mine at times | dedicated |

- Absolute Windows times on the VM cannot stand for CI: every Python instruction is emulated, while
  git and psmux run natively. Python-bound phases (imports, collection, pytest's own bookkeeping,
  brindle's code in test bodies) are slowed more than process-bound ones.
- Ratios between two ways of running the same files on the same machine (one process per file against
  shared workers, with against without bytecode) carry over better: both sides pay the same emulation.
  They still lean towards overstating whatever is Python-bound.
- Counts carry over exactly: how many processes a file starts, of which programs, how many folders it
  copies and removes. Those are properties of the tests, not the machine.
- The Mac numbers are inflated by its load (wall/CPU ratios near 0.5 on the git-heavy files); its
  per-phase *shares* and counts are what this write-up leans on, not its seconds.

### The person's question first: one process per file against shared workers

(a) one pytest process per file, two at a time, as the test-windows job runs; (b) one pytest run over the
same 12 files under xdist with two workers. Wall and CPU of everything each side started (on Windows a
Job Object counts every descendant; on the Mac the reaped children's rusage).

| run | Mac (a) per file | Mac (b) one xdist run | VM (a) | VM (b) |
|---|---|---|---|---|
| repeat 1 (a first) | 99 s wall, 156 s CPU, load 7→12 | 129 s wall, 186 s CPU, load 12→22 | PENDING-VM | PENDING-VM |
| repeat 2 (b first) | 257 s wall, 257 s CPU, load 30→23 | 180 s wall, 224 s CPU, load 22→30 | PENDING-VM | PENDING-VM |
| repeat 3 (a first) | 398 s wall, 306 s CPU, load 23→34 | 256 s wall, 263 s CPU, load 34→19 | | |

On the Mac this is **noise-dominated and inconclusive**: whichever side ran under the lighter load won,
and CPU itself rose with load (the same 12 files took 156 to 306 CPU seconds). What can be said without
the noise is what each side pays per process, measured inside each process (next table): that part is
what shared workers save, and it is a bounded share of the total.

Import and collection, per pytest process (from the per-file run; seconds):

| file | Mac: start + conftest + collection | VM: start + conftest + collection | VM: first test's setup (session fixtures) |
|---|---|---|---|
| test_peer (smoke run, Mac idle) | 0.10 + 0.21 + 0.04 = 0.35 | 0.43 + 0.73 + 0.22 = 1.38 | 3.09 |
| test_conflict_resolve (smoke run) | 0.10 + 0.21 + 1.14 = 1.45 | 0.43 + 0.73 + 5.54 = 6.70 | 2.11 |
| the other ten | 0.1–0.4 + 0.1–0.5 + 0.05–3.4 | PENDING-VM | PENDING-VM |

Note on what shared workers do and don't save: under xdist **every worker collects every file**, so
collection (the test modules' own imports) is paid once per worker, not once per file; what is saved per
file is interpreter start, the conftest import (brindle itself), the session fixtures (the `repo`
template's git runs, the claude stub), pytest's temp-folder cleanup at the end (below) and the exit.

Bytecode (`pytest --collect-only` of `test_conflict_resolve`, 7 runs each, medians):

| | no .pyc for src, tests, site-packages | with .pyc | cost of compiling |
|---|---|---|---|
| Mac | 3.71 s wall, 2.58 s CPU | 1.06 s wall, 1.04 s CPU | 1.5 s CPU per process |
| VM | PENDING-VM | PENDING-VM | PENDING-VM |

The first process that imports a module writes its .pyc (src/brindle is installed editable, the venv's
site-packages are writable, pytest caches its rewritten test modules too), so on CI every process after
the first finds them. Compiling is paid by the first two processes on each runner, not by 443: about
12 runners × 2 × 1.5 s, well under a minute in all. `uv sync --compile-bytecode` would save only that.
The import cost that remains with .pyc present (executing brindle's modules, about 1 s CPU per process
on the Mac) is only removed by not starting a new interpreter per file.

### Per phase, Mac against Windows

The 12-file run, two files at a time. Seconds summed over the files.

| phase | Mac (12 files, loaded) | VM (4 slow files finished) | VM smoke (test_peer + test_conflict_resolve) | Mac smoke (same 2) |
|---|---|---|---|---|
| process start to pytest loading the plugin | 2.7 | PENDING-VM | 0.85 | 0.19 |
| conftest import and pytest start-up | 2.6 | PENDING-VM | 1.47 | 0.42 |
| collection | 13.8 | PENDING-VM | 5.76 | 1.18 |
| setup (fixtures) | 116.8 | PENDING-VM | 5.68 | 1.11 |
| call (test bodies) | 373.1 | PENDING-VM | 7.62 | 1.71 |
| teardown | 5.6 | PENDING-VM | 0.03 | 0.02 |
| session end (session fixtures, temp cleanup) | 12.9 | PENDING-VM | 0.01 | 3.97 |
| exit | 8.4 | PENDING-VM | 1.06 | 0.38 |
| file wall | 537.9 | 1305 (daemon_actions 560, pipeline 395, sessions 185, active_ping 165) | 22.5 | 9.0 |
| Mac wall for those 4 files | | 429 (184, 97, 76, 72): **3.0x** | | **2.5x** |

### What the files do: process launches and temporary folders (Mac counts; the same on Windows)

Over the 12 files (Mac run):

| | launches | seconds starting them | seconds until reaped |
|---|---|---|---|
| git | 7,317 (6,387 in test bodies, 930 in fixtures) | 45.8 | 214.8 (40% of the files' wall) |
| tmux / psmux | 1,916 (1,832 in test bodies) | 14.0 | 29.6 |
| python (brindle children) and other | 86 | 0.4 | 1.9 |
| `shutil.copytree` (the `repo` and workspace templates) | 1,128 | | 31.2 |
| pytest removing older runs' temp trees at session end | 10 | | 12.6 |
| `tmp_path` made | 959 | | 0.7 |

Per launch, measured in the same smoke run on each machine: git 44 ms on the VM against 17 ms on the Mac;
psmux 20 ms against tmux 5 ms; `sh` (brindle runs a repo's checks through it) 285 ms on the VM, one
start took 1.5 s. On Windows one `subprocess.Popen` became 3.1 OS processes on average (256 processes in
the Job Object for 82 launches in `test_conflict_resolve`): `Git\cmd\git.exe` starts the real git, the
venv's `python.exe` starts the base interpreter, and console programs get a `conhost.exe`.

The cProfile of `test_pipeline` on the Mac (44 s): 26.4 s under `brindle.git.run_env` (1,593 calls),
23.3 s waiting in `subprocess.communicate`, 15.6 s in `workspaces.create` (git worktree add and its
hooks), 3.8 s in `fork_exec` itself, 1.6 s in sqlite. The Windows profile: PENDING-VM.

### Ranked causes

Shares are of the gap between Windows (about 129 min of file time) and what the same work costs on
Linux/macOS. PENDING-VM marks a share that still rests on the two-file smoke run and the four finished
files rather than the full sample.

1. **Process launches, mostly git (about half the gap, PENDING-VM).** The tests start a git process
   every few milliseconds of test time (about 600 per slow file; 7,317 in the sample), and psmux on top.
   Each launch costs 2.5–3x the Mac's on the VM and turns into about three OS processes; every new
   executable image and every file it opens passes Defender's real-time scan. This sits mostly in the
   call phase (61 min on CI) and the `repo`/workspace fixtures in setup.
   - Fix: call git's binary directly (`Git\mingw64\bin\git.exe`, found once from `git --exec-path`)
     instead of the `Git\cmd` launcher, for brindle and for the tests: halves the processes per git run.
     Expected saving: PENDING-VM (micro: launcher vs binary).
   - Fix: CI only: put the checkout, `%TEMP%` and the venv under a Defender exclusion
     (`Add-MpPreference -ExclusionPath` on the runner) or Dev Drive. Expected saving: PENDING-VM.
   - Fix: cut the git runs the tests make that are not what they test: build each repo layout once per
     process and copy it (as `repo` already does) for the worktree fixtures in test_daemon_actions,
     test_pipeline and test_disk_cleanup (`workspaces.create` runs git worktree add, config and hook
     installs per test). Expected saving: a third of their git runs, PENDING-VM in minutes.
2. **Per-process fixed cost (a fifth to a quarter of the gap, PENDING-VM).** Interpreter start, the
   conftest import (brindle), the session fixtures and exit: 1.4 s + about 3 s on the VM against 0.35 s
   + 0.7 s on the Mac per file, paid 443 times. Bytecode is not the issue (written by the first process).
   - Fix: shared workers (the other worker's branch): pays this once per worker instead of once per file.
     Expected saving: (fixed cost − collection) × (443 − workers). On the VM's figures about 4 s × 440 ≈
     30 min of compute; on x64 CI less (emulation inflates it), PENDING-VM.
3. **pytest's temp-folder cleanup at session end (PENDING-VM, small but per process).** Each pytest
   process keeps the three newest `pytest-N` folders and removes the older ones' whole trees when it
   ends: one process per file means every file's tree (repos, worktrees) is deleted again by a later
   process, inside the timed run. Mac: 12.6 s over 12 files. On NTFS with Defender deletion is slower.
   - Fix: give each process its own `--basetemp` under the runner's temp folder: pytest then removes
     nothing of other runs, and an ephemeral runner needs no cleanup. (`tmp_path_retention_count = 0`
     would delete more, not less.) Expected saving: the whole cleanup, PENDING-VM.
4. **Copying templates (`shutil.copytree`).** 1,128 copies, 31 s on the Mac; 2.3x slower per copy on
   the VM in the smoke run. Fix: fewer files in the template (no hooks samples: `git init --template=`)
   and copy only what a test changes. Expected saving: PENDING-VM.

## Inferred, not measured

- How the VM's Defender compares with the runner's: not checked on a runner.
- That the CI runner's per-launch costs are between the Mac's and the VM's: the VM's git and psmux are
  native ARM64, only Python is emulated, so the VM's launch costs are a fair proxy; its Python-bound
  phases are not.
