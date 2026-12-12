# Where each learned rule went

`.brindle/rules/learned.md` is in every agent's prompt. It was cut from 72
items to 25 rules (counting the opening paragraph) plus the 5 mechanical checks. This maps every old item to
where its lesson is now. Old learned rules are named by their id; full old
text is in git history.

The frontmatter (`deny_patterns`, `require_tests_for`, `direct_spawn_allowed`)
is unchanged, so the 5 mechanical checks are all kept.

brindle scopes rule packs only by profile (a profile's `rules:` list), not by
file, area or platform. So a narrow rule moved to a comment or docstring at
the code it guards, not to another pack.

## The rules now in learned.md

The names are used by this map only; find a rule by how it starts.

| Name | Rule starts with |
| --- | --- |
| Intro | "Full coverage is not a goal" |
| T1 | "Extend an existing test or parametrize table first" |
| T2 | "Every added test or row must catch a distinct bug" |
| T3 | "Test functions directly with database rows and fakes" |
| T4 | "Reproduce before fixing" |
| T5 | "Make sure the test really catches the bug" |
| T6 | "When trimming tests" |
| T7 | "When a function gains a call" |
| C1 | "With an optional filter" |
| C2 | "Apply a new guard or predicate to every path" |
| C3 | "Check state and claim the transition" |
| C4 | "A result computed from an earlier snapshot" |
| C5 | "Deny by default" |
| C6 | "A failed computation or lookup is unknown" |
| C7 | "Just before a kill, stop, delete or reap" |
| C8 | "Don't delete, move or reset" |
| C9 | "Replace a file through a unique temp file" |
| C10 | "In a multi-step delivery" |
| C11 | "Commit work a reply promises" |
| C12 | "Never put keys, tokens or other secrets" |
| W1 | "brindle runs on Windows too" |
| W2 | "Repo checks and done_when run under cmd.exe" |
| P1 | "Before reporting done" |
| P2 | "Run every requested probe or check" |
| P3 | "Check a doc's claims" |

## Testing rules (not from reviews)

| Old item | Now |
| --- | --- |
| Intro: full coverage is not a goal | Kept (Intro); "fails on the base" is in T4 |
| Extend an existing test or table first | Kept as T1 |
| Every added test catches a distinct bug | Merged into T2 |
| `check_new_tests.py` and `variant` marker | Merged into T2 |
| Database rows and fakes, fake clock | Merged into T3 |
| Under one second, `slow` marker | Merged into T3 |
| `brindle baseline` | Merged into T4 |

## Learned rules

| Id | Title | Now |
| --- | --- | --- |
| 8967a6e2 | Lookup ignores caller's filter and races on detached work | Kept as C1 |
| 6bd8a8a9 | Same title, other profile | Exact repeat of 8967a6e2: C1 |
| 634c00cd | Bug fix not reproduced or root-caused | Merged into T4 |
| 298b715f | Same title, other profile | Exact repeat of 634c00cd: T4 |
| 9ff0b711 | Missing regression test for lifecycle issue | Merged into T4 and T5 |
| eb35d432 | Same title, other profile | Exact repeat of 9ff0b711: T4 and T5 |
| 51af2bc2 | Regression test ineffective | Merged into T5 |
| a5242626 | Same title, other profile | Exact repeat of 51af2bc2: T5 |
| 45e97b5c | Regression coverage removed while trimming tests | Kept as T6 |
| 4a977e9a | Same title, other profile | Exact repeat of 45e97b5c: T6 |
| 1a2ca134 | Paused-session recovery leaves credentials blocked | Merged into C2 |
| 5a9063bb | Same title, other profile | Exact repeat of 1a2ca134: C2 |
| f5acb9e9 | Shared guard applied at one call site only | Merged into C2 |
| 87c375d0 | Tests assert exact user-facing copy | Merged into T1 |
| ed107119 | Test mock incomplete after function addition | Kept as T7 |
| 15ac2877 | Check-then-act race in review state transitions | Kept as C3 |
| 58312e78 | Stale response handling in web chat | Merged into C4 |
| c784ecbb | Stale snapshot overwrites concurrent edits | Merged into C4 |
| c12d66a1 | Failed hook exit treated as allow | Merged into C5 |
| 2bbd4c30 | Managed-device resolver drops denied member policy | Merged into C5 |
| fcf5f071 | Failed git or overlap check reads as empty result | Merged into C6 |
| 2a006c37 | Failed recheck keeps stale negative state | Merged into C6 |
| 801c9de5 | Destructive action on stale or unguarded state | Merged into C7 |
| e428ea32 | Termination inferred from a missing marker | Merged into C7 |
| 3ced0494 | Cleanup removes state that later actions still need | Kept as C8 |
| 43fdb4cd | Failure-safe mutation incomplete | Merged into C9 |
| 22abfd5e | Concurrent write to config file causes race | Merged into C9 |
| 6efef4af | Partial multi-step delivery stranded after failure | Kept as C10 |
| a6cd1967 | Work released before the reply is delivered | Kept as C11 |
| 1150b51d | Secret exposure in credential error | Kept as C12 |
| cf9c7227 | Missing parameterized test case | Merged into P1 |
| 226b9029 | Docs deliverable ignores the brief's requirements | Merged into P1 |
| 8f43abb2 | Incomplete coverage of an enumerated set | Merged into P1 |
| ed9980c4 | Requested probes skipped or inferred | Kept as P2 |
| 1946ec21 | Docs claims stronger than their source | Kept as P3 |
| 05a9357b | Rewind point missing for first turn | Already at the code: `src/brindle/rewind.py`, `baseline_ref` and `snapshot` |
| 188f14c5 | Regression in tmux version compatibility | Already at the code: `src/brindle/tmux.py`, the chained-command helpers |
| 074b12b7 | Implicit cross-resource dependency by string ARN | Moved to a comment in `deploy/aws/brindle-ci-bedrock.yaml` |
| 200fea08 | Check gate stalls due to API change (`cancel`) | Moved to a comment in `src/brindle/gates.py`, `check_summary` |
| f6ae9636 | Model permission mismatch in policy and routing | Moved to `src/brindle/pro/team_policy.py`, `model_allowed` |
| eb5d2120 | Test deletion allows bypass of coverage | Already at the code: `src/brindle/rule_checks.py`, the `require_tests_for` check; `scripts/check_new_tests.py` counts only added, modified and renamed files |
| a170d30e | Diff parser misinterprets hunk content | Already at the code: `src/brindle/conflicts.py` hunk parser and `src/brindle/rule_checks.py`, `parse_diff` |
| ff6a01f8 | Request context lost in ThreadPoolExecutor | Moved to `src/brindle/spawn.py`, `carry` |
| f236c4fa | Background git or keychain call re-prompts the person | Moved to a comment in `src/brindle/keystore.py` (persisting a refusal was already there) |

## Windows-safe code

Where the table says "already", the code or check script stated it before this
change.

| Old bullet | Now |
| --- | --- |
| `paths.native`, `same`, `key` | W1; already in the `src/brindle/paths.py` docstring |
| `paths.sql_same` in SQL | Already in `paths.sql_same`; enforced by `scripts/check_folder_spelling.py` |
| Provider config and gcloud credentials per OS | W1; moved to `provider_homes.effective_home` and `native/cloud.py` `_adc_path` |
| Repo lines through `spawn.shell_line` | Moved to `spawn.shell_line` |
| Checks and done_when that cmd.exe runs | W2; already enforced by `spawn.check_refusal` |
| Start programs through `spawn` | W1; full-path advice moved to `spawn.start`; the frontmatter check is unchanged |
| POSIX-only imports behind `pidctl.WINDOWS` | Enforced and explained by `scripts/check_posix_only.py` |
| `pidctl.probe` and `exists` | W1; already in the `src/brindle/pidctl.py` docstrings |
| `private_file.write_text` | W1; already in `src/brindle/private_file.py` |
| `open_shared` and `private_file.replace` | W1; already in `src/brindle/private_file.py` |
| `filelock`, never `fcntl.flock` | W1; moved to the `src/brindle/filelock.py` docstring |
| `paths.match_key` and `pattern=True` | Moved to `paths.match_key` |
| tmux and psmux pane ids | W1; moved to `tmux.list_panes` |
| `newline="\n"`, UTF-8, ASCII console | W2 |
| `DB(":memory:")` in tests | Merged into T3 |
| When to skip a test on Windows | W2; `tests/conftest.py` `_windows_sh()` already shows finding `sh` |
| `tests/windows_known_failures.txt` entries | Moved to a comment in `scripts/windows/known_failures.py` |
