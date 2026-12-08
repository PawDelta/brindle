# The 18 handles the daemon soak gained on Windows

`tests/test_daemon_soak.py::test_daemon_leaks_nothing_under_load` on main (421455ef and before)
counted the whole process's handles with `GetProcessHandleCount` after one warm-up round and after
one more round, allowing 16 more (`HANDLE_DRIFT`). CI runs 47734613858, 47890839488 and 47946824961
(both attempts) failed it with the same numbers: `assert 425 <= (407 + 16)`. Run 47946824961
(branch fix/dependency-advisories) changes only lockfiles; its one Python change is
opentelemetry-api 1.45.1 -> 1.45.2. Main at 421455ef passed (run 47945721166).

That old test recorded no census, so neither run's artifact says which kinds the 18 were. The test
on this branch (`census`, `record`) records each kind and the live locks, and counts after a
`gc.collect()`.

## Identified

**The 18 were kernel Semaphores of Python locks that only a reference cycle held: a
`LicenseError` cached for the request by `license.request_cached`, together with the frames its
traceback held. The opener is the routing read (`routes_read._routing`): the frames held its local
`ThreadPoolExecutor`, the pool's finished threads and their locks.** On CPython 3.12 for Windows
each `_thread.lock`/`RLock` holds one Semaphore (soak-semaphores.md). They were not leaked: the
cyclic collector frees them. But the old count, taken without a collection, saw them or not
according to when the collector last ran, which depends on how many objects the whole process has
allocated. That is why the outcome repeated exactly on one tree and flipped with a change that opens
nothing (opentelemetry's change is one regular expression and a length check in
`trace/propagation/tracecontext.py`).

How the cycle formed: with no Pro login, `license.current()` raises `LicenseError`.
`request_cached` stored that exception in the request's memo and raised the same object on every
later call in the request. Each raise extended its traceback, so it held the frames of every call
site that asked (908 traceback objects and 454 `inspect.BoundArguments` per round on the VM), and
through their `f_back` links their callers' frames: `team_policy.managed_models` <-
`managed_models.current` <- `agents.managed` <- `autopilot.effective_profile_model`/`cost_tier` <-
`routes_read._routing`. One of those frames, `wrapped` in `request_cached`, holds the memo itself:
memo -> exception -> traceback -> frame -> memo. When the request ended the memo was dropped, but
the cycle kept it all.

### Evidence (seen on the Windows 11 ARM64 VM, x64 CPython 3.12.14)

- Tree: 878011e6 (fix/dependency-advisories) with its own uv.lock (opentelemetry-api 1.45.2),
  synced into a folder of its own on the VM. Main's test as it is passed 3 of 3 there: the VM's
  jump is 12, under the allowance of 16.
- A probe (main's load: ROUNDS=2, EVENT_CLIENTS=10, one warm-up) recorded after each round the
  `GetProcessHandleCount` total, the census by kind before and after one `gc.collect()`, and,
  with `gc.DEBUG_SAVEALL`, what held each lock the collection found unreachable:
  - totals 475 after the warm-up, then 487, 489, 479, 481 after rounds 1 to 4; the census after a
    collection 475, 475, 477, 467, 469. What the collection freed was always Semaphores only:
    `{'Semaphore': 12}` (or 11) after every round, none after the warm-up.
  - the locks in that garbage: `threading.Condition <- threading.Event <- threading.Thread <- set
    <- ThreadPoolExecutor <- frame routes_read.py:_routing` (4), the executor's own `Semaphore` and
    lock (4), `threading.Event <- brindle.spawn.Deadline <- Context` (2), the frame chains above
    `_routing` as listed.
  - the garbage also held 908 `traceback` objects, 454 `inspect.BoundArguments` (the `bound` local
    of each pinned `request_cached` frame) and 6 `brindle.pro.license.LicenseError`.
- With the fix (below) in the same tree: totals 475, 475, 477, 467, equal to the census after a
  collection; the collection freed no handle and found no lock in garbage. Main's test as it is
  passed 3 of 3. The +2 Semaphores a round that remain on that tree are the finished threads the
  old `background_reads_end_with_the_test` fixture kept (soak-semaphores.md), fixed on this branch.
- This branch's soak (census after a collection, `leaks`) passed on the VM before the fix as well:
  it never counted cycle garbage.

Reasoned, not seen: that CI's 18 against the VM's 12 is the same garbage with more of it. The
routing read starts one pool thread per sign-in probe (`max_workers=len(probes)`), one per provider
CLI found, and each pool thread held adds two Semaphores; a runner with more provider CLIs on PATH
holds more. No CI run was made to confirm it (none were to be run).

## What changed

- `src/brindle/pro/license.py`, `request_cached`: the memo keeps a copy of the error without its
  traceback (`copy.copy` keeps the type, the message and any attributes, not the traceback, cause or
  context), the first caller gets the original, and each later caller a fresh copy. Nothing the memo
  holds refers to a frame, so the frames and their locals go when the caller is done with the error.
- `tests/test_pro_license.py::test_a_requests_cached_license_error_holds_no_callers_frame`: with
  the collector off, a caller's local must be freed after it asked twice in one request. It fails
  on the old `request_cached`.
- `tests/test_daemon_soak.py`: the comments that called the 18 an unproven thread-pool bundle now
  point here. Its limits are unchanged; no drift allowance was raised.
