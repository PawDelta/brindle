# Fewer processes started by tests: test_daemon_actions and test_pipeline

Follows `scripts/windows/suite-time-profile.md` ("Who launches git", ranked causes 1B and 2). Test
plumbing only: no product code changed, no test removed, skipped or weakened, the same 242 tests
(188 + 54) pass.

What changed:

- **`tests/git_lines.py`** (new). `sh(cmd, cwd)` is conftest's `sh()` with a shortcut in front: a line
  made only of git commands joined by `&&` (each optionally after `NAME=value` words, which sh sets for
  that command alone; a `cd <dir>` step; a final `|| true`) runs as git itself, one command at a time,
  no shell in between. It stops at the first failure and raises what `sh()` raises:
  `subprocess.CalledProcessError` naming the line, with the exit status and the stdout and stderr so
  far; success returns all the commands' stdout, stripped. On Windows it first writes Windows paths
  with forward slashes, as conftest's `_sh_line` does for sh. Anything a shell would read differently
  (any other `||`, `;`, pipes, redirects, `$`, globs, a `~` sh would expand, a quote left open, a
  command that is not git) goes to conftest's `sh()` unchanged.
- **`git_lines.adopt_root(db, checkout)`**: `workspaces.adopt_root` for a checkout no row names yet,
  with the row recorded from what is known instead of three git runs (`toplevel`, `main_repo_root`,
  `get_base`): the checkout's own real path, the main checkout read from `.git` (a worktree's `.git`
  file names its gitdir, whose `commondir` leads to the main `.git`), no `brindle-base` on the branch,
  and the same slug, name, base and tmux session the product computes (`_db_slug`, `_unique_name`,
  `default_branch`, `_session_name`). **Proven, not assumed:** in every test process the first call for
  a main checkout and the first for a linked worktree also run the real `adopt_root` and compare the
  two rows field by field (all but `created_at`); later rows are recorded without git only once they
  matched. If they ever differ, that kind falls back to the real `adopt_root` for the rest of the
  process and a `UserWarning` names both rows. So on Windows CI the proof runs again, per process. Run
  with `-W error::UserWarning`, the two files pass on the Mac (the check caught a wrong `commondir`
  join while this was written, which is how it should work).
- `tests/test_daemon_actions.py`: `sh` from `git_lines`; the `world` and `lead` fixtures use
  `git_lines.adopt_root`. `_commit` and every test-body `sh()` line are git-only and now run as git.
- `tests/test_pipeline.py`: `sh` and `adopt_root` from `git_lines` (13 calls, `_reported` included).
  Its `sh()` lines are git-only and now run as git.

## Measured

`scripts/windows/profile_suite_time.py run <out> --jobs 2 tests/test_daemon_actions.py tests/test_pipeline.py`
on the Mac, before (this branch's base) and after; launches counted by the program the test process
started, every phase. On the Mac `sh()` starts `/bin/sh` with the line as a string, which the profiler
counts as one git launch (the gits sh starts are its children, not counted); on Windows the same line
is one `sh.exe` launch plus its gits. So the table separates `sh()` lines from git started directly.

| launches | before | after | change |
|---|---|---|---|
| `sh()` lines (Mac: `/bin/sh`; Windows: Git's `sh.exe`, then its gits) | 427 (363 + 64) | 3 (3 + 0) | −424 |
| git started directly by the test process | 4,178 (2,507 + 1,671) | 4,068 (2,417 + 1,651) | −110 |
| of which: from `adopt_root` (`world`, `lead`, test_pipeline's 13 calls) | 654 | 9 (the per-process proof) | −645 |
| of which: the git commands of former `sh()` lines, now run by `git_lines.run` | 0 (inside the shell) | 562 | +562 |
| psmux / tmux | 483 (397 + 86) | 487 (401 + 86) | (product polling) |
| python, other | 23 | 23 | |
| tests | 242 passed | 242 passed | |

(Per file, before / after: test_daemon_actions `sh()` lines 363 / 3, direct git 2,507 / 2,417;
test_pipeline 64 / 0 and 1,671 / 1,651. Product-side counts move by a few dozen between runs, the
daemon's polling loops; the sites `profile_suite_time.py sites` names for the fixtures moved exactly:
`world` 432 git → 0; `lead`'s 93 (`adopt_root`) → 0, its 62 `sh()` lines now run as git; `_reported`
441 → 378 (its 21 `adopt_root` calls), its 21 `sh()` lines now run as git. Former `sh()` lines show
up as `tests/git_lines.py:run` in `sites`.)

Of the 3 `sh()` lines left, 2 are `test_daemon_api._repo_template` (that module's template build,
which test_daemon_actions imports; not one of the files in scope) and 1 is a line the parser handed to
the shell at run time.

**These counts carry over to Windows exactly**: how many processes a test starts, of which programs,
is a property of the tests, not of the machine (suite-time-profile.md, "Machines"). On Windows the
change removes about 424 `sh.exe` launches and 645 git runs from these two files (each git run there
is three OS processes: `Git\cmd\git.exe`, the real git, `conhost`).

**Seconds on Windows are expected, not measured** (no Windows run was made for this; real CI is the
proof). With the VM's per-item figures from suite-time-profile.md (an `sh()` line 210 ms, a git run
58 ms; the converted lines held 562 gits for 424 lines, 1.3 a line): 424 × (210 − 1.3 × 58) ms ≈ 57 s
plus 645 × 58 ms ≈ 37 s, **about 95 s of the two files' 455 s on the VM** (311 + 144). The Mac's own
seconds are not a measure of this (its wall time drifts with its load: 55 / 21 s before, 55 / 22 s
after, at a load average of 10–20 from other agents).

### test_disk_cleanup.py: the change left for later, measured

`tests/test_disk_cleanup.py` was added to the scope late and is **unchanged on this branch**: the
worker's permission check refused the edit, and its other holder will make it. The whole change is one
line, line 26:

    from conftest import sh        ->        from git_lines import sh

That also covers `_worktree`'s dated `git add -A && GIT_AUTHOR_DATE='…' GIT_COMMITTER_DATE='…' git
commit` line and the `cd` in `shipped`. Measured without editing the file: a temporary test module,
never committed, imported its tests and replaced its module-level `sh` with `git_lines.sh`, run under
`profile_suite_time.py run --jobs 1` on the Mac:

| launches | before | with `git_lines.sh` |
|---|---|---|
| `sh()` lines | 82 | 3 |
| git started directly | 2,163 | 2,273 (110 of them the git commands of the 79 converted lines) |
| psmux / tmux, other | 160, 9 | 160, 9 |
| tests | 95 passed | 95 passed |

The 3 lines left are the two `echo … > file` lines (`test_disk_cleanup.py` around lines 1294 and 1297),
which need a real shell, and `git_snapshots`' `repo` build (`cd proj && …`, in `git_snapshots.py`,
once per process). Expected on the Windows VM, not measured: 79 × (210 − 1.4 × 58) ms ≈ 10 s of the
file's 179 s.

## Left for when conftest.py, test_disk_cleanup.py and test_sessions.py are free

- **conftest's `sh()` delegating to the helper**, unchanged: at its top,
  `commands = git_lines.lines(cmd)` and, when that is not None, `return git_lines.run(commands, cmd, cwd)`.
  Then every file's git-only lines skip the shell (suite-time-profile.md counts 513 `sh()` lines in its
  12-file sample alone), and test files import `sh` from conftest again; `git_lines.sh` can go.
  `git_lines` imports nothing from conftest at module level, so there is no import cycle.
- **The `root` fixture in test_sessions.py** (204 git runs in the sample, `adopt_root` again): switch it
  to `git_lines.adopt_root`.
- **test_disk_cleanup.py**: the one-line import above.
- conftest's `_build_repo` (7 git runs per process): already a template; shared workers remove it.

## Chosen not to change, and why

- **`lead`'s `git config` and `git worktree add`**: two git runs, now without the shell. Building
  `proj` + `sess` once per process with `git_snapshots.restore_or_build` would replace them with three
  folder copies and a rewrite of git's path records, which on Windows (30 ms a `copytree`, 58 ms a git)
  is no clear win, and adds a copied state to get right.
- **`_reported` (test_pipeline) as a snapshot** (`git_snapshots.workspaces_once` around its
  `workspaces.create`): it would save about 18 git runs a call, but `create` installs the attribution
  hook, which writes the absolute `core.hooksPath` into the worktree's `config.worktree`;
  `rewrite_git_paths` and `git_snapshots._path_records` do not relocate that file, so a copy's
  commits would run the hook of the test that built the snapshot, and later `install_attribution_hook`
  calls would chain to it. Fixing that means changing `git_snapshots.py`, outside this task. Its
  `adopt_root` and `sh()` lines are converted.
- **`_worktree`**: in test_disk_cleanup.py only (see above); this task's two files have none.
- **Git commands in test bodies called through brindle** (`main_repo_root`, `install_attribution_hook`,
  `missing_identity` …): the product doing what the tests test; caching them is product work
  (suite-time-profile.md, fix 1C).
