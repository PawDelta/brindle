# psmux 3.4.0: `list-panes -a` leaves out a session that doesn't answer

brindle's fix: commit ce57747a, "A pane listing that failed is unknown, never 'every pane is dead'"
(`git log --grep "pane listing"`). Its message gives the source reference: psmux 3.4.0's
`list-panes -a` walks its sessions and, at exit 0, prints nothing for one that doesn't connect,
authenticate or answer within 500 ms (psmux's `src/main.rs`). Until then brindle read the shorter
listing as those panes being dead, and `cull.sweep` could pause a live session.

## Identified

Seen on the Windows 11 ARM64 VM on 2026-12-08 (03:39 UTC) with psmux 3.4.0 (20aa1d7 2026-10-13), the
psmux on the VM's PATH. The run is `scripts/windows/real_machine_proof.py probe`; its record is under
`probe_psmux_listing` in `scripts/windows/release-proof.json`. An earlier probe the same night (02:36 UTC)
gave the same result.

Two private sessions on a server name of the probe's own (`-L probe92dc8188`), never the default one:
`probe92dc8188-calm` and `probe92dc8188-busy`. Each psmux session is its own server process. The busy
session's server process (`psmux.EXE server -s probe92dc8188-busy -L probe92dc8188`) was suspended with
`NtSuspendProcess`, so it couldn't answer at all.

| When | Command | Exit | Took | Output |
|---|---|---|---|---|
| both running | `psmux -L probe92dc8188 list-panes -a -F "#{session_name} #{pane_id} #{pane_pid}"` | 0 | 0.031 s | `probe92dc8188-busy %1 6212`<br>`probe92dc8188-calm %1 11752` |
| busy suspended | same | **0** | 1.109 s | `probe92dc8188-calm %1 11752` |
| busy suspended | `psmux -L probe92dc8188 list-sessions` | 0 | 0.531 s | `probe92dc8188-busy` (the name only, no windows or date)<br>`probe92dc8188-calm: 1 windows (created Mon Dec  7 19:39:23 2026)` |
| busy suspended, again | `list-panes -a` as above | **0** | 1.063 s | `probe92dc8188-calm %1 11752` |
| busy resumed | `list-panes -a` as above | 0 | 0.031 s | both sessions again |

At exit 0, with nothing on stderr, the listing left out the suspended session's pane both times. It took
about 1 s against 0.03 s normally, which fits a wait of about 500 ms on that session (twice, perhaps
once to connect and once to read). Nothing in the exit status or output tells a caller that a session
was skipped. `list-sessions` names the silent session but gives no details for it.

Afterwards both sessions were ended with `kill-session` (exit 0). psmux's spare server for the probe's
server name (`server -s __warm__ -L probe92dc8188`) was still running after that, and the probe ended it
by its pid. The record lists it under `ended_by_pid_after_kill_session`.
