# Windows follow-up branch

The local branch `feat/windows-followup` (tip `ad0cf97b`, built 2026-12-06) holds
the Windows follow-up to PR 606: every first-parent commit that the local
`brindle/session-2` has beyond `origin/brindle/session-2`, except the merge of
`feat/plan-send-back-anytime` (that work is PR 615). Nothing was pushed; the
remote, PR 606 and PR 615 were not touched.

## How it was built

1. `git branch feat/windows-followup origin/brindle/session-2` (origin tip
   `7e4bf56d`), upstream unset so a bare push has nowhere to go.
2. `git merge origin/main` (`bb5525e6`, Release 0.6.15). Needed: every Windows
   merge from `dea7adef` on was made after `f09d7d7c` had merged that same main
   tip into `brindle/session-2`, so the Windows commits sit on main's code, and
   without it the diff against `brindle/session-2` would also show main's two
   newer commits (#621, #622: `PlanReader.tsx`, `DocPresence.tsx`,
   `App.startup.test.ts`, `readerClient.test.ts`, version files).
3. `git cherry-pick -x -m 1` of the 92 follow-up commits below, oldest first
   (`-m 1` takes each merge's change against `brindle/session-2` as it stood;
   `-x` records the source commit in every message).

## Classification

All 105 commits of `git log --first-parent origin/brindle/session-2..brindle/session-2`,
oldest first.

| Class | Count |
|---|---|
| Follow-up (picked) | 92 |
| Merge of origin/main (replaced by step 2) | 6 |
| Merge of origin/brindle/session-2 (already in the base) | 6 |
| plan-send-back (left out) | 1 |
| Anything else | 0 |

| # | Commit | Subject | Class |
|---|---|---|---|
| 1 | 4ea54842 | Merge fix/plan-firewall-refusal | follow-up (picked) |
| 2 | 46d69c7e | Merge origin/main | main merge |
| 3 | a6ba809c | Merge origin/brindle/session-2 | session-2 merge |
| 4 | 8bbeed18 | Merge origin/main | main merge |
| 5 | af37cf95 | Merge feat/plan-send-back-anytime | **plan-send-back: left out** |
| 6 | e2f056e3 | Merge origin/brindle/session-2 | session-2 merge |
| 7 | 5b590dd2 | Merge origin/brindle/session-2 | session-2 merge |
| 8 | 28a13bf0 | Merge origin/brindle/session-2 | session-2 merge |
| 9 | 152d9304 | Merge origin/brindle/session-2 | session-2 merge |
| 10 | 8ef6013f | Merge origin/main | main merge |
| 11 | d0dca3c6 | Merge origin/main | main merge |
| 12 | d1710676 | Merge origin/brindle/session-2 | session-2 merge |
| 13 | 27e7d73e | Merge origin/main | main merge |
| 14 | f09d7d7c | Merge origin/main (bb5525e6) | main merge |
| 15 | dea7adef | Merge feat/win-repo-checks | Windows (picked) |
| 16 | fbddf0fa | Merge fix/mux-error-env-values | Windows (picked) |
| 17 | 90e898fb | The stalled-repo count test no longer loses the healthy repo's count under load | follow-up, not Windows-specific (picked; supervisor's call: a tests-only fix made in this session, on no other PR) |
| 18 | 15bf3d22 | Merge fix/win-test-pipe-clients | Windows (picked) |
| 19 | c1d2fed4 | Merge feat/check-posix-only | Windows (picked) |
| 20 | 13a4ca41 | Merge chore/win-suite-remeasure | Windows (picked) |
| 21 | 96fbd617 | Merge fix/win-claude-state-lock | Windows (picked) |
| 22 | 2f72d27c | Windows triage: mark the parts whose bucket failures are gone | Windows (picked) |
| 23 | 41bdfb79 | Merge fix/win-native-stop | Windows (picked) |
| 24 | bda74b6f | Merge fix/win-dir-descriptors | Windows (picked) |
| 25 | 60e6ca8d | Merge fix/win-codex-hook-launcher | Windows (picked) |
| 26 | 8f25efad | Merge fix/win-audit-private-files | Windows (picked) |
| 27 | 019c3816 | Merge fix/win-path-spelling | Windows (picked) |
| 28 | 0a46b11b | Merge fix/win-daemon-restart-mcp | Windows (picked) |
| 29 | f27f5bfa | Windows triage: part 7 is done | Windows (picked) |
| 30 | f07c79ba | Merge fix/win-scope-quoting | Windows (picked) |
| 31 | b7cbcfbd | Merge fix/win-worktree-trash-git-text | Windows (picked) |
| 32 | 3c54b165 | POSIX-only check: drop nine uses the Windows fixes removed | Windows (picked) |
| 33 | ae5f46a5 | Merge the Windows test list by union (.gitattributes) | Windows (picked) |
| 34 | 42aa5a72 | Merge fix/win-test-helpers | Windows (picked) |
| 35 | c5dc3c5d | Merge fix/win-untraced-failures | Windows (picked) |
| 36 | 53afb1ee | Windows triage: part 5's bucket failures are gone | Windows (picked) |
| 37 | be18dcc7 | Merge fix/win-permission-paths | Windows (picked) |
| 38 | f2dbdb49 | Merge fix/win-replace-open-file | Windows (picked) |
| 39 | eab066d7 | Windows triage: part 23's bucket failures are gone | Windows (picked) |
| 40 | 03518edc | Merge fix/win-other-platform-skips | Windows (picked) |
| 41 | 46034a40 | Merge fix/win-daemon-info-shared-read | Windows (picked) |
| 42 | 1adfc12b | Merge fix/hook-failure-fails-closed | Windows (picked) |
| 43 | 4f24b824 | Windows triage: part 17's bucket failures are gone | Windows (picked) |
| 44 | 1099755a | Windows launch test: a broken check now refuses by answer | Windows (picked) |
| 45 | 064f8897 | Merge fix/win-shell-provider-prompts | Windows (picked) |
| 46 | 478a8998 | Merge fix/win-posix-imports | Windows (picked) |
| 47 | b15ae9c3 | Windows triage: part 14 is fixed | Windows (picked) |
| 48 | 074fd515 | Merge fix/win-branch-names-long-paths | Windows (picked) |
| 49 | 9d8ab919 | Merge fix/win-gitbash-credential-regression | Windows (picked) |
| 50 | 30f2397c | Windows: the files still failing, split into groups | Windows (picked) |
| 51 | 57f143c5 | Windows: the shared brief for group workers | Windows (picked) |
| 52 | cc1bf250 | Windows groups: g16 done | Windows (picked) |
| 53 | b96a7618 | Merge fix/win-group-16 | Windows (picked) |
| 54 | 0c5cde77 | Windows groups: g22 done | Windows (picked) |
| 55 | dee0ca8b | Windows groups: files no worker owns | Windows (picked) |
| 56 | 07106ae4 | Windows groups: g18-helper done | Windows (picked) |
| 57 | 04fa95dc | Merge chore/win-suite-remeasure-2 | Windows (picked) |
| 58 | 0b8432c6 | Windows triage: part 8 is fixed | Windows (picked) |
| 59 | 029a61ef | Merge fix/win-test-stub-clis | Windows (picked) |
| 60 | fcc67bd6 | Merge fix/win-group-22 | Windows (picked) |
| 61 | 3bb9b0c2 | Windows groups: g24a done | Windows (picked) |
| 62 | abdd1c55 | Windows groups: 19a split, 19c created | Windows (picked) |
| 63 | d820108a | Windows groups: g19a done | Windows (picked) |
| 64 | 9eb29953 | Merge fix/win-checks-in-cmd | Windows (picked) |
| 65 | 929ffae2 | Windows groups: g30a, g30b, g30d, g18a done | Windows (picked) |
| 66 | fad5aead | Merge fix/win-group-19a | Windows (picked) |
| 67 | 078caa24 | Windows groups: g19b done | Windows (picked) |
| 68 | 6cfeb947 | Merge fix/win-group-24a | Windows (picked) |
| 69 | 8e2846eb | Windows groups: g19c done | Windows (picked) |
| 70 | 0745c1b0 | Windows triage: part 19 is fixed | Windows (picked) |
| 71 | 9b08a0a6 | Windows groups: g24b done | Windows (picked) |
| 72 | ebbdc65a | Windows triage: part 22 is fixed | Windows (picked) |
| 73 | 435092e1 | Windows groups: g18c done | Windows (picked) |
| 74 | dbc39741 | Merge fix/win-group-30a | Windows (picked) |
| 75 | 01b88207 | Merge fix/win-group-30b | Windows (picked) |
| 76 | 2595f577 | Windows groups: g30c done | Windows (picked) |
| 77 | e3df6f34 | Merge fix/win-group-18a | Windows (picked) |
| 78 | 103791d8 | Merge fix/win-group-30d | Windows (picked) |
| 79 | c29ad42c | Merge fix/win-group-19b | Windows (picked) |
| 80 | f75ecd28 | Merge fix/win-group-19c | Windows (picked) |
| 81 | b4e9a819 | Merge fix/win-group-24b | Windows (picked) |
| 82 | ecae86ff | Merge fix/win-private-files-audit | Windows (picked) |
| 83 | 24ef7032 | Merge fix/win-group-18c | Windows (picked) |
| 84 | 38eb4bc1 | Merge fix/win-group-30c | Windows (picked) |
| 85 | 6e818be3 | Windows groups: g18b done | Windows (picked) |
| 86 | 5039927d | Merge fix/win-group-18b | Windows (picked) |
| 87 | aad05fa1 | Merge fix/win-task-repo-root-spelling | Windows (picked) |
| 88 | aa3b8e7c | Merge fix/win-launch-tests-private-file | Windows (picked) |
| 89 | c9f4edd7 | psmux test: a kill-window's target is checked among the calls | Windows (picked) |
| 90 | 4bbc3129 | Merge chore/win-suite-remeasure-3 | Windows (picked) |
| 91 | 46ec765b | Merge fix/win-last-posix-three | Windows (picked) |
| 92 | 5d5ce05d | Merge fix/win-last-product-three | Windows (picked) |
| 93 | 238e90a8 | Merge fix/win-folder-spelling-one-place | Windows (picked) |
| 94 | 74206efc | Checks: private-file and folder-spelling checks run before a merge and in CI | Windows (picked) |
| 95 | fd834eca | Merge fix/win-posix-only-check-clean | Windows (picked) |
| 96 | 4e4f8c61 | Checks: the POSIX-only check runs before a merge and in CI | Windows (picked) |
| 97 | 02191f07 | Merge fix/win-folder-spelling-session-sync | Windows (picked) |
| 98 | c8fb098b | Merge chore/win-suite-remeasure-4 | Windows (picked) |
| 99 | 7fdc612d | Merge fix/win-worktree-pool-fill-wait | Windows (picked) |
| 100 | 723e8102 | Merge fix/win-psmux-servers-pile-up | Windows (picked) |
| 101 | 38d9ee46 | Merge fix/win-conftest-reaps-test-servers | Windows (picked) |
| 102 | 5280cb1b | Merge fix/trust-folder-test-intermittent | follow-up (picked) |
| 103 | b8f5a17a | Windows triage: parts 12, 18 and 24 are fixed | Windows (picked) |
| 104 | cb651e99 | Windows triage: parts 5, 14, 16 and 23 have no failing test | Windows (picked) |
| 105 | b0a529bb | Merge chore/win-suite-remeasure-5 | Windows (picked) |

`fix/plan-firewall-refusal` (#1) is plan code but is not plan-send-back: it was
listed as follow-up work and none of its commits are in `origin/main` or
`origin/brindle/session-2`. plan-send-back is not in either of those refs
either (its commits `298c9917` and `46ed25ce` are reachable from neither).

## Conflicts

None. The `origin/main` merge and all 92 cherry-picks applied cleanly; no
cherry-pick came out empty. No later Windows commit builds on plan-send-back's
files, so leaving it out needed no change to any picked commit.

## Proof

`git diff feat/windows-followup brindle/session-2 --stat`:

```
 .../screens/Session/Visuals/PlanReader.test.tsx    | 26 ++++++++++++----------
 app/src/screens/Session/Visuals/PlanReader.tsx     |  2 +-
 .../screens/Session/Visuals/ReviewRail.test.tsx    |  2 +-
 app/src/screens/Session/Visuals/Visuals.test.tsx   |  2 +-
 src/brindle/plans.py                               | 12 ++++++----
 tests/test_plans.py                                | 10 +++++++++
 6 files changed, 35 insertions(+), 19 deletions(-)
```

These are exactly the six files of `git diff af37cf95^1 af37cf95`
(plan-send-back). Comparing the two full diffs, the only differences are
blob hashes and hunk line offsets (commits that landed after plan-send-back
moved nearby lines); every added and removed line is the same.

Suite and checks on `feat/windows-followup` (`ad0cf97b`, macOS):

| Command | Result |
|---|---|
| `uv run python -m pytest -q -n 6 -m "not serial" -p scripts.windows_allowlist` | 6425 passed, 10 skipped (190.95 s) |
| `uv run python -m pytest -q -m serial -p scripts.windows_allowlist` | 18 passed, 6552 deselected (37.28 s) |
| `uv run python scripts/check_private_files.py` | 85 mode-based private writes; 0 new, 0 stale |
| `uv run python scripts/check_posix_only.py` | 0 unguarded POSIX-only uses |
| `uv run python scripts/check_folder_spelling.py` | 0 bare folder compares; 0 new, 0 stale |
| `uv run python scripts/check_test_quality.py` | 6453 tests; 0 new issues; 34 grandfathered |

## Opening the pull request later

`feat/windows-followup` is based on `origin/brindle/session-2`, so its pull
request should target that branch until PR 606 merges, then `main`. If main
moves before then, merge `origin/main` into it again.
