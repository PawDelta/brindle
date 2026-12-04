# RCA: replacing brindle.app in Finder while brindle runs leaves no app

- **Dates:** 2026-12-03 16:33 EST (installing 0.6.13) and 2026-12-04 08:35 EST (installing 0.6.14)
- **Status:** The fix has been reviewed and ships in the next release.
- **Severity:** high. The user ends with no brindle app and an engine that has crashed. Sessions and data in `~/.brindle` are not lost.

## Summary

A user who drags a new `brindle.app` from the DMG onto Applications and chooses Replace, while brindle is still running, can end up with no app at all. Finder deletes the old bundle and writes the new one file by file over several seconds. During that window brindle's own background processes start programs from inside the bundle. macOS kills a program started from a half-written binary, Finder's write of that file fails with an I/O error, and Finder cancels the copy and deletes everything it wrote.

The downloads were never broken. Both DMGs are notarized and pass signature checks.

## Impact

- Anyone updating by drag-and-replace with brindle running. brindle keeps an engine, sidebars, MCP servers and agent hooks alive after its window closes, so "running" includes "I closed the window".
- It is a race. In a controlled reproduction it destroyed the bundle in 3 of 5 runs.
- The in-app updater is not affected: it swaps the bundle with a rename, so there is no half-copied window.
- Result for the user: no app in Applications; the engine logs `FileNotFoundError: …/engine/python/bin/python3`; agents keep running in tmux without supervision until brindle is reinstalled.

## Timeline (2026-12-04, from the macOS unified log)

| Time | Event |
|---|---|
| 08:35:34.87 | Finder finds an existing `brindle.app` (`ChildCreateLock … dupFNErr`, the normal trigger for the Replace dialog) and asks whether to replace (`com.apple.sx:AppMove should replace`). |
| 08:35:40.35 | Deleting the old bundle: `RmDir returned -47 (fBsyErr)` for `/Applications/brindle.app` and for `Contents/Library/LoginItems/brindle.app`. Files in use by running brindle processes are left behind. |
| 08:35:42.16 | The copy starts. |
| 08:35:51.37 | `amfid` (code-signing validation) runs: something is starting a binary. |
| 08:35:51.39 | `CopyWriter: pwrite failed. status: ioErr errno: [5: Input/output error]`, `got ioErr while handling kFileCopyItem` for a file in `engine/licenses`, then at 08:35:52.00 for `brindle-desktop`. |
| 08:35:57.34 | The copy is cancelled (`userCanceledErr`) with writers stopped on `python3` and `libpython3.13.dylib`. Finder deletes what it wrote (`Delete if not open … fnfErr` for `brindle-desktop`, `python3`, `libpython3.13.dylib`). |
| after | `/Applications/brindle.app` does not exist. `~/.brindle/app-daemon.log` ends with `couldn't pause the running sessions on the way out` and `FileNotFoundError` for the bundle's `python3`. |

The 2026-12-03 16:33 incident shows the same sequence (`dupFNErr` at 16:33:22, the copy error and cleanup at 16:33:58, the same daemon traceback).

## Root cause

brindle starts programs from inside its own app bundle while Finder is replacing that bundle.

**Proven:**

1. Finder's replace is not atomic: delete, then a multi-second file-by-file copy (log above).
2. Starting a program from the destination during that copy makes the replace fail and leaves no bundle. Reproduced with Finder's own replace into a scratch folder:

   | Condition during the replace | Result |
   |---|---|
   | Nothing running from the bundle | Replaced correctly, 4 of 4 |
   | One long-lived process running from the bundle | Replaced correctly, 1 of 1 |
   | A loop starting the bundled `python3` every 0.2 s | Bundle gone, 3 of 5 |

3. A program started from a half-written signed binary is killed by macOS (`Killed: 9` on every attempt in a direct test).
4. brindle has several sources of exactly that exec pressure, all reacting to "my install changed":
   - `upgrade.reexec()` (each session's sidebar): retries `os.execv` of the install every 0.5 s until it works.
   - `mcp_stdio._ready()` (each session's MCP server): spawns `<install> mcp --check` whenever the install's stamp changes.
   - The daemon: sees `install.changed()`, exits, and on the way out spawns `_cull` from the bundle (the traceback in the log).
   - Agent hooks, pane traps and helper processes: command lines that name `<bundle>/…/python3 -P -m brindle …`, fired by the agent CLIs at any time.

   This logic was written for `uv`/PyPI upgrades and assumes an install that is either absent or complete.

**Inferred, not proven:**

- Which of the four sources fired first in the two real incidents. The log shows validation activity at the moment of failure but does not name the process.
- The kernel mechanism that turns "a half-written binary was started" into an I/O error for Finder's writer. A plain `pwrite` loop did not get the error under the same race; only Finder's copy engine did.

## What it was not

- Not a bad build or download: both DMGs verify (`codesign --deep --strict`, `spctl`: Notarized Developer ID, stapled).
- Not Python writing bytecode into the bundle: tested, it writes none.
- Not something recreating the folder: the "file exists" error is Finder's normal conflict detection. (This was my first, wrong reading of the log.)

## Contributing factors

- brindle is designed to keep running after its window closes, so users reasonably believe it has quit.
- Hook and helper commands embed the bundle path, so they keep pointing into the bundle through a replace.
- The daemon's exit path needed the bundle's Python and failed with a traceback when it was gone.
- No test covers replacing the app while brindle runs. `app/scripts/smoke_bundle.sh` tests a finished bundle; the upgrade tests cover package installs.
- Same days, separate bugs that made diagnosis harder:
  - 0.6.13's quarantine prompt could send the app to the Trash (fixed in 0.6.14, #604). A trashed copy from 2026-12-03 16:36 suggests this also happened once.
  - On the affected developer machine, macOS had over 100 registered copies of `brindle.app` with the same bundle ID (build outputs, test stubs, mounted images, Trash), some unsigned or damaged. Launching "brindle" could open one of those and show "damaged and can't be opened". Scratch copies made during this investigation added to that and were removed.

## Fix (branch `fix/app-replace-while-running`)

Nothing starts the engine of an app bundle until the bundle is **settled**: key files present, unchanged for 2 s, and the whole bundle passing `codesign --verify --deep --strict`, which fails while any file is missing or partly written. New module `src/brindle/app_install.py`.

- `upgrade._exec` refuses an exec into an unsettled bundle. Sidebars and MCP servers wait for the complete copy, then move to it.
- `spawn._guard` refuses to start the engine's own programs once its install changed and until the bundle settles. `cull_detached` no longer fails with a traceback when the app is gone.
- `providers.brindle_invocation()` returns a launcher script in `~/.brindle/bin` when the engine runs from a signed app. Hooks, pane traps and MCP commands name it instead of the bundle's Python. It starts the engine only from the copy last vouched for, and reads that copy's fingerprint again after scanning its executables for quarantine marks, so a copy that arrives during the scan is not started. A copy nothing has vouched for is verified by the launcher itself as soon as it has been quiet for 2 s, without waiting for the engine to vouch for it. Only one launch verifies at a time, under a lock next to the stamp: the launches that were waiting use its result (its stamp, or its failure, which is final for them) instead of running `codesign` again. The launcher never takes the download's quarantine mark off: it checks and stamps only a copy that carries none. A shell can't tie that removal to the very files whose signature passed (it can't hold them open as the engine does, nor open a symlink itself), so a marked copy is left to the engine, which clears it through its open files once the signature passes and stamps it, starting as soon as the copy has been quiet for 2 s, and to the app at its launch. Every running engine process (MCP servers, sidebars, the daemon) sets that check off itself when it sees its install change, so a hook waiting on a marked replacement does not depend on anything else starting it; the daemon restarts on the new copy only once that check has ended, or 300 s after it first saw the change, whether its watch or a refused agent launch saw it first (its watch compares with the install it started on, so a copy dropped in while it starts counts); a second copy arriving as the check ends is checked too, and asking whether a copy is ready never extends the check. A hook that fires on a freshly downloaded copy before either has run waits for that stamp. The engine starts isolated (`-I -B`), as the app's own command line and daemon start it: no `PYTHONPATH`, user site-packages or outside `sitecustomize`, and no bytecode written into the signed app. A launch that still finds no vouched copy after 20 s starts nothing, logs to `~/.brindle/bin/launcher.log` and exits with a failure status. The failure matters: brindle's permission hooks are written as `… || exit 2`, so a tool call is still blocked when the engine cannot check it, as it was when the interpreter was simply missing.

### Verification

- New tests in `tests/test_app_install.py` (settling, the launcher script, no exec into a bundle being replaced): pass.
- Related suites (upgrade, spawn, providers, MCP stale engine, sidebar, Codex hooks): 165 pass.
- Full non-serial suite: 5930 pass, 10 fail. The failures are in `test_agents`, `test_session_sync` and `test_daemon_actions`; the ones re-run on untouched main fail there too.
- End to end, Finder's replace into a scratch folder with the gate and the launcher under the same pressure as the failing case: 5 of 5 runs end with a valid 0.6.14, the gate refused 14 to 16 start attempts per run, and hooks resumed on the new version without help.

### Known gaps

- Sessions started before the fix keep their old hook commands until they are next launched.
- Codex hooks keep their command (`~/.brindle/bin/codex-hook`), so existing hook trust holds; from the app, that script now runs the app's launcher instead of the engine (#605).
- The end-to-end runs exercised the gate and launcher with stand-in exec loops. A drag-replace over a running install using a full build is still pending before release.

## Follow-ups

1. Build from the branch and repeat the real drag-replace with live sessions.
2. Add a CI job for "replace the app while it runs" on macOS runners.
3. Decide how to move Codex hooks to the launcher without a trust prompt.
4. Stop test and build outputs from registering as `com.pawdelta.brindle` on developer machines.
5. Fix the Rust `E0308` in the `pty_ws` example that left the App check red on main at 0.6.14.
