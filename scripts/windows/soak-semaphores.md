# Semaphore growth in the daemon soak on Windows

**Cause (proven on macOS, confirmed by a Windows run): the test's own fixture, not the daemon.**

## Evidence

- Windows CI runs 47903386646 and 47909598863 (`test_daemon_leaks_nothing_under_load`)
  found 188, 190 and 192 Semaphore handles after the warm-up and after each of the two rounds,
  with every other kind flat.
- On CPython 3.12 for Windows every `_thread.lock` and `_thread.RLock` holds one kernel
  Semaphore: `Include/internal/pycore_condvar.h` sets `_PY_EMULATED_WIN_CV 1`, so the
  condition variable inside each lock is a `CreateSemaphore` handle. So 2 Semaphores a round
  means 2 more live locks a round. Live locks can be counted on any platform.
- The soak now records `locks_<point>`, the live locks grouped by the type of object holding
  them. On macOS each round added one lock held by a `threading.Thread` and one held by a
  `threading.Condition`. Those are a finished thread's `_tstate_lock` (only cleared by a join or an
  `is_alive()`) and the lock of its `_started` Event.
- `gc.get_referrers` led to the holder of those finished `brindle-screens` / `brindle-git-counts`
  threads (`view.read_screens_later` / `view.warm_later`, started by every snapshot read). It is a
  list in the autouse fixture `background_reads_end_with_the_test` (`tests/conftest.py`), which kept
  each thread it saw so it could join it at teardown. That is one more thread a round (the screen read).
- In production `routes_read` drops the returned thread. The thread is a daemon thread, so
  `threading` forgets it when it ends, and its locks are freed.

## What changed

- `tests/conftest.py`: the fixture now drops finished threads each time it adds one, and keeps only
  those still running for the teardown join.
- `tests/test_daemon_soak.py`: a new kind, `stopped Thread` (finished Thread objects still
  held, counted on every platform), is strict: any growth fails. Without the fixture change it fails
  on macOS with `{'stopped Thread': [1, 2]}`. The soak also records `locks_<point>`.
- Nothing under `src/` changed: with the fixture fixed, the real read routes hold no finished
  thread (`stopped Thread` stays flat).

## Confirmed on Windows

CI run 47915761185, with the fixture change: Semaphore 186, 185, 185 and 404, 402, 402 handles
in all across the three counts; live locks 125, 124, 124. Nothing grows from round to round.
