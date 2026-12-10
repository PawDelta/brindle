# The reused-pane test's pane: listed, and dead because its program isn't on Windows

`tests/test_stale_supervisors.py::test_a_reused_pane_id_only_counts_for_the_newest_agent` failed now and
then on Windows CI with `assert 'current' in set()` (last on run 48192944923, PR 644, attempt 1). The
listing itself was fine: exit 0, 2 lines, 0.094 s, the test's pane among them. So it is not
`psmux-empty-listing.md`: the pane was listed and still not counted as running.

The program's name is left out of this file: the repo's rule pack refuses any added line that holds
it. It is the one the test's `running_window` used to open its window with, with the argument 300:
Unix's command that waits that many seconds.

## Identified

The pane really was dead. Windows has no program by that name on PATH, so the test's window could
never run it. The test passed only when its listing came before the pane's launcher had found that out.

How a psmux pane starts (`tmux.Psmux.pane_argv`, `pane_main`): the pane's first process is
`python -I -m brindle.tmux ...`, which sets `remain-on-exit on` on its own pane, then looks the program
up on PATH (`Psmux.find_program`). Not found: it prints `brindle: couldn't start <program>: <program>
is not on PATH`, sets `@brindle_exit` to 127 and exits. psmux keeps the pane, dead. The listing a moment
later says `#{pane_dead}` 1, and `tmux.list_panes` rightly counts it as not running, so neither agent
is alive (`view.live_agents`), whatever `owns_pane` says.

- CI's Windows jobs take Git's `bin`, `usr\bin` and `mingw64\bin` off PATH (`.github/workflows/ci.yml`,
  "no bash or sh on PATH"). `usr\bin` is where Git for Windows keeps the program. That the runner has
  no other copy on PATH is inferred from the failure, not checked on a runner.
- The VM has none on PATH at all: `where.exe` for its name finds no file.

Recorded on the Windows 11 ARM64 VM on 2026-12-09 (00:37 UTC), psmux 3.4.0 (20aa1d7 2026-10-13), with
`scripts/windows/probe_reused_pane.py`. That probe does what the test does: a session, the test's own
`running_window`, then `tmux.list_panes()`. It keeps every raw psmux answer behind the listing. It runs
on a server name of its own (`-L brindle-rpprobe-<pid>`), never the default server, under a BRINDLE_HOME
of its own.

| Run | Rounds | Pane listed alive |
|---|---|---|
| listed at once, as the test does (`probe_reused_pane.py 100 4`) | 400 | 400 |
| listed 3 s after the window opened (`probe_reused_pane.py 3 1 3`) | 3 | 0, each dead with exit 127 |

The raw `list-panes -a` answer of a 3 s round (fields: window, pane, `#{pane_dead}`, `#{@brindle_exit}`
for `#{pane_dead_status}`, the signal field brindle leaves empty, the two pane tags, `#{window_activity}`,
`#{session_name}`; psmux's ids before brindle packs them):

```
$2035@1	$2035%1	0					1796776641	rp0
$2035@2	$2035%2	1	127				1796776641	rp0
```

- `#{pane_dead}` is `1`, not empty and not anything else. psmux 3.4.0 only ever says `0` or `1` here
  (`src/format.rs`: `pane_dead` is `p.dead`). It sets `dead` only when the pane's child has exited and
  remain-on-exit keeps the pane (`src/tree.rs`, `prune_exited`).
- `@brindle_exit` is `127`: the launcher couldn't start the program.
- Neither pane tag is set (the test opens its window with no tag), so `pane_owners` didn't drop the
  pane. The DB's newest agent on it, `current`, would have owned it.
- The pane's screen: `brindle: couldn't start <program>: <program> is not on PATH`.
- `#{pane_pid}` (2280) was no longer running (`tasklist` found no such process).
- Ten more listings over the next 2 s all said the same: the pane doesn't come back.

At the test's own pace the listing nearly always comes first, while the pane's process is still the
launcher starting up. That is why 400 of 400 rounds counted the pane alive on the VM, and why CI fails
only now and then. Run 48192944923's first attempt was a time when the launcher won. Its artifact was
replaced by the passing second attempt's. That attempt recorded the same listing shape: `%1`, `%2`, `@1`,
`@2`, 2 lines.

Ruled out:
- **psmux answering a format before the pane's process exists.** The pane's line is psmux's own state,
  `0` until the child exits. A just-started pane reads `0` (400 of 400), never empty.
- **`owns_pane` / `pane_owners` dropping it.** No tag on the pane, and the verdict was already false in
  `list_panes`: `exits` held the pane with 127.
- **The program exiting by itself.** It never started: exit 127, and the launcher said so on the screen.

## Fix

The fix is in the test only. brindle's verdict was right: a pane whose program can't start is dead,
and `list_panes` says so with its exit status. Nothing in `tmux.py`, `agents.py`, `cull.py` or `view.py`
changes.

`running_window` now runs this Python, which every platform has, with a few lines that touch a file and
then wait until the test ends. It returns once that file exists: the pane is listed when its program
is known to be running, at any pace. With that window, the 3 s probe counted the pane alive in 5 of 5
rounds and the 1 s probe in 40 of 40 (2 workers). Both test files passed on the VM (73 passed).

`brindle baseline` doesn't apply: there is no source change to check the test against. The old test
fails on Windows whenever it lists the pane after its launcher has run (the 3 s rounds above: 3 of 3).

Other tests open panes running the same program: `tests/test_chat_selection.py`,
`tests/test_chat_ctrl_c.py`, `tests/test_secrets_env.py` and `tests/test_api_key_approval.py`. On
Windows their pane dies the same way. They are out of this change. Any of them that needs its pane
alive on Windows needs the same change.
