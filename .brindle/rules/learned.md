---
name: learned
description: Rules every profile in this repo follows, including ones learned from repeated review findings
deny_patterns:
  - sleep
  - retry
  - timeout.*=.*[0-9]+
require_tests_for:
  - tests/conftest.py
# Every process the daemon can reach starts through brindle.spawn (read,
# action, start, detach); only these files may start one directly.
direct_spawn_allowed:
  - src/brindle/spawn.py          # the gate itself
  - src/brindle/tmux.py           # starts the tmux server; changes run at tmux's own priority
  - src/brindle/cli.py            # CLI commands: editor, pager, attach, the person's terminal
  - src/brindle/demo.py           # `brindle demo`
  - src/brindle/upgrade.py        # re-execs the CLI
  - src/brindle/watch.py          # `brindle watch` and the sidebar: tmux attach
  - src/brindle/sidebar_logo.py   # the sidebar pane's own tmux display
  - src/brindle/native/tools.py   # the native agent runner's own tool calls (in the agent's process)
  - src/brindle/native/lsp.py     # the native agent runner's language server
  - scripts/*                     # repo scripts
---
Full coverage is not a goal. A new feature needs a test of its main path (a
failure-path test only when that path matters); a bug fix needs one regression
test. Refactors, renames, docs, config, wording and pure glue need no new tests.

## Tests
- Extend an existing test or parametrize table first. Never test wording, constants, defaults, enum values, entry-point registration or mock arguments. Unless the task requires the copy, assert stable state (a data-state, an error role, the branch taken), keeping the behaviour check. (87c375d0)
- Every added test or row must catch a distinct bug; a missing feature or regression test, or a test with no distinct bug, is a blocker. `scripts/check_new_tests.py` checks unique coverage; mark a deliberate input variant `@pytest.mark.variant("why")`.
- Test functions directly with database rows and fakes: no network, a fake clock, at most one end-to-end test per feature. Aim under 1s a test (the call limit is 10s) and mark a necessary slow one `@pytest.mark.slow("why")`. Share costly setup in a module fixture, copied per test. Use `DB(":memory:")`, never a disk commit per row: about 1,400 on-disk commits passed the 60s hang cutoff on a busy Windows runner.
- Reproduce before fixing: write a test of the reported symptom or race that fails on the unmodified code, fix the root cause, see it pass. A test that passed before proves nothing. Check with `brindle baseline -- <one test>` (`--base REF` to override), not by stashing. (634c00cd, 298b715f, 9ff0b711, eb35d432)
- Make sure the test really catches the bug: deterministic (no real waits or repeated attempts) and driving the actual failing path. With React frame or observer callbacks, assert after flushed `act()` calls so commits and the frames they schedule have run. (9ff0b711, eb35d432, 51af2bc2, a5242626)
- When trimming tests, keep one for every failure path (such as a launch failure becoming its error code), and confirm with coverage before removing any. (45e97b5c, 4a977e9a)
- When a function gains a call, mock that call too in every existing test that patches its neighbours. (ed107119)

## Code
- With an optional filter, None means "any" only if the caller means any; a missing value must never match a live resource of another identity. A second trigger of an action respects the in-flight work instead of cancelling or replacing it; test it through the real dispatch code. (8967a6e2, 6bd8a8a9)
- Apply a new guard or predicate to every path that reads that state (status reconciliation, sweeps, live and paused sessions alike), sharing one function (for example, session recovery clearing a credential block on both live and paused sessions), and test the full sweep. (f5acb9e9, 1a2ca134, 5a9063bb)
- When a value's shape or meaning changes, update everything that reads it (comparisons, regexes, parsers, fallbacks), and make sure placeholders like "-" aren't accepted as real values. (42d91844, bb2ed8dd, d6b14e1f)
- Check state and claim the transition in one atomic step under the same per-worker lock, revalidate, and publish a result only once the decision is owned. (15ac2877)
- A result computed from an earlier snapshot, including an async UI response, records its base: if live state moved, discard it or rebase onto the current state. Test a concurrent edit while it is pending. (c784ecbb, 58312e78)
- Deny by default. A hook or check allows only on explicit success: killed by a signal, timed out, nonzero or no usable output all deny (test the signal kill too). A denied policy propagates, never falls back to a default or looser one. (c12d66a1, 2bbd4c30)
- A failed computation or lookup is unknown, never "empty" or "no". A failed git or overlap call raises or uses the whole diff; choose the review prompt only once the overlap is known. A failed recheck takes the safe path, not the earlier negative answer. Test both: make the git call raise and assert the whole-diff prompt is used; let a first lookup return "no" and make the recheck fail. (fcf5f071, 2a006c37)
- Just before a kill, stop, delete or reap, re-read ownership, attachment, activity and dirty state, and skip if changed. Guard every destructive path. A missing marker or record means unknown: leave the process running. Test a change between plan and act, and a real sweep with the marker absent. (801c9de5, e428ea32)
- Don't delete, move or reset a repo, worktree or session while a pending action refers to it; keep it, or derive identity from a stable source. Test such an action through to launch. (3ced0494)
- Replace a file through a unique temp file in its folder, so a failed write keeps the old content; clean up, and serialize read-modify-replace if concurrent changes must survive. (43fdb4cd, 22abfd5e)
- In a multi-step delivery (paste, then submit), durably record each completed step and, once re-authorized, resume only the rest; never strand a half-sent item that a later check reads as user input and won't resend. (6efef4af)
- Commit work a reply promises only once the transport confirms the write. On disconnect, cancellation or no confirmation, release or roll it back, so no worker waits forever; keep slow start-up off the reply path. Test through the real transport: a blocked write and a cancellation notification. (a6cd1967)
- Never put keys, tokens or other secrets in errors, logs or responses. (1150b51d)

## Windows
- brindle runs on Windows: use its helpers for processes, paths, files and locks (their docstrings say how); the repo checks refuse the rest.

## Work and reports
- Before reporting done, check every item the task or review asked for (doc sections, length, visuals and their order, figures, exclusions; a test case a review asked for is in the parametrize list). For "all of X", build the list from the source, give each a task or a stated deferral, and check the total. An unmet item is a blocker. (cf9c7227, 226b9029, 8f43abb2)
- Run every requested probe or check through normal permissions and record the real outcome and exact refusal. Escalate what you can't run; never infer or bypass it. (ed9980c4)
- Check a doc's claims about what the product enforces, a statistic measures or an installer does against the code and guide, with the source's scope and denominator; say which providers or platforms a limit applies to. (1946ec21)
- Classify each probe or status result as definitively failed, definitively ok, or unknown, and send unknown results (None, timeouts, 503s, connection refused) through the same retry and backoff path as other transient errors. Raise a terminal error only on a definitive negative. Keep every raise that can stop a worker inside the retry loop's try block so it cannot exit on the first attempt. (learned 2027-01-02 from 4 reviews of dev.gpt-sol work: Unknown probe result skips the retry path; rule 7837d3db)
- When a readiness or status check gates on a saved choice or enum field, handle every value the source can return, including defaults such as auto and org-decided states, and decide readiness from the observed live state rather than from the stored choice alone. Add a test for each returned value, including the first-run default, that asserts the displayed status and the completion path agree with the live state. (learned 2027-01-02 from 3 reviews of dev.gpt-sol work: Readiness predicate ignores defaulted or org-decided state; rule 5e68bfe5)
- When a guard records or looks up a refused credential or route, compute its identity from the same composed candidate (after role overrides) that the dispatch path uses. Use that one candidate for both lookup and recording, and test a role that overrides a field the identity hashes through the real dispatch path. (learned 2027-01-02 from 3 reviews of developer work: Guard identity computed on a different profile than the one dispatched; rule bfb123da)
