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
- Each Windows part checks its own results against the known-failures list and fails when a file of
  its share has no result; `test-windows` passes when every part did. The `windows-results-*`
  artifacts feed the timings and the list, and decide nothing.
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
  `scripts/ci_timings/*.json` (each file's median over the runs; the mean until the Heavy files
  section below). `ci_shards.py plan <system>` prints the predicted longest job for each shard count.
- On Windows the files `ONE_WORKER` in `scripts/ci_shards.py` names run all their tests on one xdist
  worker of their part (Heavy files, below).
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

## Heavy files

The 18-part run (48348332830) did not fix `tests/test_sessions.py`: alone in its part but for ten
tiny files, it still took 439 test-seconds and one of its waits failed, so the gate failed again.
A part to itself was not what it needed.

### Evidence

From the `windows-results-*` artifacts of the four runs. The events files are not uploaded, but each
result file lists a file's tests grouped by the xdist worker that ran them (the driver reads the
workers' event files in turn), each worker's in the order it ran them. So a stretch of tests that are
consecutive in collection order is one worker's, and the number of stretches says how many workers
shared the file.

| Run | Layout | Its part | Its tests of the part's | Test-seconds | Worker stretches | Failed | Part's pytest | Part's job |
|---|---|---|---|---|---|---|---|---|
| 48294446732 | 12 round-robin parts | 10, 37 files | 78 of 525 | 141 | 1 | 0 | 206 s | 230 s |
| 48307128164 | 12 round-robin parts | 10, 37 files | 78 of 526 | 226 | 1 | 0 | 302 s | 335 s |
| 48345889744 | 16 parts by time | 4, 71 files | 78 of 588 | 495 | 8 | 3 | 318 s | 356 s |
| 48348332830 | 18 parts by time | 2, 11 files | 78 of 156 | 439 | 7 | 1 | 184 s | 215 s |

- What slows down is its real psmux tests: the ten `test_recovery_reconciles_from_tmux_after_a_crash_at_each_step_of_a_launch`
  cases took 4 to 12 s each on one worker and 21 to 37 s each in run 48345889744. The failures are the
  short real-time waits (`inside.wait(5)`, `leaving.join(10)`, a pane not yet listed).
- Spreading it bought no time: 184 s of pytest spread over the workers (run 48348332830) against 141 to
  226 s on one worker. Its tests take one worker's time however many workers they are given.
- The other heavy files, alone or nearly alone in their parts in both new runs, do not slow down:
  - `tests/test_active_ping.py`: 264 and 398 test-seconds on one worker, 278 and 317 alone on 9 and 10
    stretches; its part's job went from 336 and 486 s to 131 and 142 s. Spreading it pays.
  - `tests/test_pipeline.py`: 179 and 297 on one worker, 215 and 188 on 7 and 9 stretches.
  - `tests/test_daemon_actions.py`: on 8 to 10 stretches in all four runs, 203, 233, 257 and 319 s,
    every test passed. There is no one-worker run to compare with, and nothing failed, so it is left
    as it is.
- Not the same effect: run 48348332830's longest part was part 16 (5.35 min), with 474 test-seconds
  against 300 predicted, spread over mid-size files (`test_shared_plan_docs.py` 96 s against 59,
  `test_scoped_checks.py` 96 against 69, on one worker in every run). That is the runner, not spreading.

### Cause

The parts do not pass their files longest first: `ci_shards.assign` sorts each shard, so a part's
files reach pytest in name order, as round-robin parts did. What changed is the file's company. In
a round-robin part `tests/test_sessions.py` was 78 of about 525 tests, and xdist's `worksteal` (an
even split by test count, then each idle worker taking the tail half of the longest queue) left them
on one worker while the other three ran other files. In a time-balanced part it is a large share of
fewer tests (78 of 156 at 18 parts), so the first split already cuts it in two and the steals hand
its tail to the rest. Then three or four of its psmux tests run at once on the 4-vCPU runner, each
takes 2.4 to 2.7 times as long, and the waits run out.

### Options, by their longest Windows part

With 18 parts, the median timings, and `MODEL` (job = 88 s + share / 2.49; a file on one worker is a
floor of 88 s plus its seconds under its part's job):

1. Order the files within the part: no order holds 78 of 156 tests to one worker under `worksteal`
   (they span at least two of the four first quarters, and steals take the tail). Its part as now:
   3.6 min, with the failing waits.
2. Weigh it by its seconds beside itself (467 s): it gets a part entirely alone, and the four workers
   still share it. 4.6 min by `MODEL`; run 48348332830 is all but this layout (3.6 min, one failure).
3. Split its tests across parts. Each part's result file would need a name of its own (they are named
   per file), and each part's `check` would need to know which of the file's tests are its own;
   `known_failures.outcomes` already merges tests by name, and `ci_shards.read_run` already sums a
   file's seconds over result files. A slice still spreads over its part's workers unless kept on one. Two halves,
   each on one worker: 3.4 min by `MODEL` (floor 88 + 113 s), level with the rest of the plan.
4. Keep its tests on one worker: 5.2 min by `MODEL` (88 + 226 s), from 10 parts up. Measured parts
   whose longest file ran on one worker took 38 to 88 s over that file's seconds (`test_pipeline.py`
   179 s, job 230 s; 297 s, 335 s; `test_active_ping.py` 264 s, 336 s; 398 s, 486 s), so about 3.0 to
   5.2 min, near 4.1 min (184 + 62 s) on a middling runner.

Chosen: 4. It is the only layout in which this file's tests have passed (both round-robin runs), it
costs no time against spreading (the file takes as long either way), and it leaves three workers of
that part free. Option 3 would bring its part to about 2.6 min, but each half needs option 4 too, so
it is the next step if the next run shows this part as the longest.

### What changed

- `ONE_WORKER` in `scripts/ci_shards.py` names `tests/test_sessions.py` for Windows.
  `known_failures.py run` hands the part's named files to `suite_triage.py` (`--one-worker`), whose
  plugin gives xdist a scheduler (`pytest_xdist_make_scheduler`): xdist's `loadscope` with each named
  file as one unit, sent first, and every other test a unit of its own for whichever worker has room,
  so no worker idles at the end. A test the driver stops (a hang) is not run again on the worker that
  replaces it, as under `worksteal` (`loadscope` would queue it again;
  `test_shared_workers_record_a_hang_and_the_tests_after_it_still_run[one-worker]` shows it).
  Parts without a named file keep `worksteal`.
- `ci_shards.py plan` counts a one-worker file's seconds as a floor under its part's job. The plan
  flattens at 10 parts now (5.2 min). `SHARDS` stays 18: more parts cost nothing, and they hold every
  other part near 288 test-seconds (3.4 min), well under the floor, so a part that runs over its
  prediction as part 16 did (1.58 times) is less likely to become the longest.
- `ci_shards.py timings` writes each file's median over the runs, not the mean, so one starved part
  or slow runner does not set a file's weight. `scripts/ci_timings/windows.json` is rewritten from the
  same three runs: `tests/test_sessions.py` 288 to 226 s, 5,435 to 5,176 test-seconds in all. Linux
  and macOS come from one run each, so they are unchanged.
- The deal is unchanged. By test-seconds the part with `tests/test_sessions.py` also gets about 62
  test-seconds of other files, which the other three workers finish long before it.

### What the next CI run must show

1. `test-windows` passes, with no test of `tests/test_sessions.py` failing.
2. In the `windows-results-*` artifact of its part, `tests__test_sessions.py.json` lists the file's 78
   tests in their collection order without a break: one worker.
3. Its test-seconds back at one-worker values (141 to 226 s), and its part's job about 4.1 min (3.0
   to 5.2), probably the longest; the other parts about 3 to 3.5 min.
4. Then `uv run python scripts/ci_shards.py timings <that run> 48307128164 48294446732`, the three runs
   with `tests/test_sessions.py` on one worker, and if its part was the longest by more than the
   others' spread, split it (option 3).
