# CI test shards, balanced by measured time

Goal: the shortest wall-clock CI run. Runner minutes are not the constraint (the org's plan allows
500 concurrent jobs, 50 of them macOS); the longest job is.

## How it works

- `scripts/ci_shards.py` deals whole test files into shards, longest first, each to the shard with
  the least time so far, from per-file seconds measured in CI (`scripts/ci_timings/<system>.json`).
  A file the timings don't name (a new test file) counts as the median file, so nothing is dropped.
  Every file lands in exactly one shard, and no shard ends more than the longest single file above
  the mean.
- `SHARDS` in `scripts/ci_shards.py` is the only place a count lives. The `changes` job runs
  `ci_shards.py matrix` and hands the matrices to the test jobs; each matrix entry carries its own
  count, so the matrix and `--test-shard K/N` (Linux, macOS: `scripts/pytest_shard.py`) or
  `--part K/N` (Windows: `scripts/windows/known_failures.py run`) cannot disagree.
- `test-windows` still downloads every `windows-results-*` artifact and fails when a test file has no
  result, so a part that did not finish, or a file no part ran, fails the gate.
- Each Linux and macOS shard runs its files' parallel tests (`-n auto -m 'not serial'`), then its
  files' serial tests (`-m serial`; a shard with none exits 5, which the step accepts), and uploads its
  junit XML as `timings-<system>-<shard>`.
- Coverage: on pull requests every Linux shard records per-test coverage and uploads its `.coverage`;
  the `new-tests` job combines them (`coverage combine`, contexts kept) and runs
  `scripts/check_new_tests.py` on the whole. One coverage job would take about 9.8 min, by far the
  longest job; combining costs about a minute after the Linux shards, which finish well before
  Windows, so it stays off the critical path.
- The static checks (`check_test_quality`, `check_private_files`, `check_folder_spelling`,
  `check_posix_only`, about 45 s) ran in front of every Linux and macOS job; they now run once, in the
  `checks` job, beside the shards.
- New timings: `uv run python scripts/ci_shards.py timings <run id> [<run id> ...]` downloads the
  runs' `windows-results-*` and `timings-*` artifacts into a temporary folder and rewrites
  `scripts/ci_timings/*.json` (each file's mean over the runs). `ci_shards.py plan <system>` prints
  the predicted longest job for each shard count.
- The by-hand `windows-suite` measurement job keeps its own eight round-robin parts.

## Measured

The job model, per system: longest job = fixed overhead + (heaviest shard's test-seconds) /
(test-seconds the job covers per wall second). Counts grow until one more shard saves less than
5 s on the longest job.

| | Before (run 48307128164) | Overhead floor | Chosen | Predicted longest job |
|---|---|---|---|---|
| Linux | 1 job, 10.6 min (pytest 9.4 min with coverage, checks 0.8 min) | 46 s | 10 shards | 1.6 min, then about 1 min of `new-tests` on pull requests |
| macOS | 2 shards, 7.7 and 5.8 min | 52 s | 12 shards | 1.8 min |
| Windows | 12 round-robin parts, 2.8 to 8.1 min | 88 s | 16 parts | 3.7 min |

The whole run should take about as long as the longest Windows part, 3.7 min plus queueing, against
10.6 min before.

### Windows

- Timings: per-test seconds from the `windows-results-*` artifacts of runs 48307128164 and
  48294446732 (the two runs in shared pytest workers), averaged per file: 456 files, 5,190
  test-seconds a run.
- Overhead: 28 s outside the test step (median of 24 parts: checkout, uv, bytecode, psmux, upload,
  job set-up) plus 60 s inside it whatever its share (xdist workers starting, collection, the serial
  pass): the intercept of a fit of the 24 parts' step time on their test-seconds, step = 60 s +
  test-seconds / 2.49, residual standard deviation 37 s. Floor: 88 s.
- Counts: 12 parts 4.4 min, 14 parts 3.9 min, 15 parts 3.8 min, 16 parts 3.7 min, and no change
  beyond: at 16 the heaviest part is `tests/test_active_ping.py` alone (331 test-seconds, 2.2 min of
  its part), and a file is never split. Chosen: 16. Splitting that file across parts is the next
  lever; it needs suite_triage.py's per-file result names to carry the part.

### Linux and macOS

- Timings: no CI job records per-file times yet, so `scripts/ci_timings/linux.json` and
  `macos.json` hold a stand-in, a local macOS junit run (parallel and serial passes, 1,026
  test-seconds), until the first run's `timings-*` artifacts replace it. The rate in the model is
  calibrated so the stand-in reproduces the old jobs' pytest time (Linux 438 and 501 s in runs
  48294446732 and 48307128164; macOS 609 and 729 s over its two shards); collection is about 1.6 s
  locally, so about 10 s per pytest invocation in CI is allowed for it.
- Linux overhead: 16 s outside pytest (checkout, apt tmux, uv), 10 s for each of the two pytest
  invocations, 10 s to upload coverage on pull requests: 46 s. Counts: 6 shards 2.1 min, 8 1.8 min,
  10 1.6 min; 11 and 12 save about 4 s each. Chosen: 10. On pull requests `new-tests` follows (full
  checkout, uv sync, download and combine coverage, the check: about 1 min, estimated), still ending
  before Windows.
- macOS overhead: 32 s outside pytest (checkout, brew tmux 16 s, uv), 10 s per pytest invocation:
  52 s. Counts: 8 shards 2.3 min, 10 2.0 min, 12 1.8 min; 13 saves about 4 s. Chosen: 12.
- These predictions are less sure than Windows': the stand-in's per-file weights come from a
  loaded 18-core Mac, not the 4-vCPU Linux or 3-core macOS runners.

### What the first real CI run must show

1. Every job green, and `test-windows` passing with no "Test files with no result": every file ran
   in exactly one part.
2. Windows: 16 parts, the longest at most about 4.3 min (3.7 min plus one residual), most likely the
   one holding `tests/test_active_ping.py`; the others close together.
3. Linux: 10 shards, each at most about 2 min, and the same number of tests passed in all shards
   together as the one job passed before; on a pull request `new-tests` runs and passes, and its
   time.
4. macOS: 12 shards, each at most about 2.3 min.
5. Then `uv run python scripts/ci_shards.py timings <that run> 48307128164 48294446732`, commit the
   new `scripts/ci_timings/*.json` (Linux and macOS from real runners at last), refit `MODEL` from
   that run's job times, and rerun `ci_shards.py plan` for each system to see whether the counts
   still sit where the curve flattens.

## The first real run (48345889744)

Measured on the pull request's first CI run, with the stand-in timings and counts of 10, 12 and 16.

| System | Predicted longest job | Longest job | The rest |
|---|---|---|---|
| Linux, 10 shards | 1.6 min | 2.6 min | 1.9 to 2.6 min |
| macOS, 12 shards | 1.8 min | 2.9 min | 1.4 to 2.6 min |
| Windows, 16 parts | 3.7 min | 5.9 min (part 4) | 2.2 to 4.9 min |

- Linux and macOS ran about a minute over the prediction: the stand-in timings came from a Mac, and
  the model constants were fitted to the old single jobs.
- Windows part 4 was overloaded. It held `tests/test_sessions.py`, which took 495 s there against
  about 185 s in each of the two earlier runs, and three of that file's tests failed on waits of 5
  to 10 seconds of real time (a thread join after `pause_for_exit`, a pane not yet listed). The
  same tests passed in both earlier runs. The part holding `tests/test_active_ping.py` alone took
  2.2 min.
- `new-tests` failed on a row of `tests/test_windows_known_failures.py` that a newer test now
  covers; the row is removed.

What changed after it:

- The timings are now from real runners: Linux and macOS from this run, Windows the mean of this
  run and the two before it, so one starved part does not set a file's weight.
- From those timings `ci_shards.py plan` stops improving at 14 shards on Linux (1.8 min) and on
  macOS (2.4 min, where one 150 s file is alone), so both counts are 14. Windows goes to 18, where the
  plan flattens (3.6 min): from there its two heaviest files, `tests/test_active_ping.py` and
  `tests/test_sessions.py`, each have a part nearly to themselves, which is what the three failed
  waits needed.
- Not done: `MODEL` is not refitted. Its constants only label the plan's predicted minutes; they do
  not change which file goes where.
