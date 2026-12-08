# Fixing what the gate run found on the Windows VM

Shared brief for workers given one group of failures from `scripts/windows/gate_run.py` on the
Windows 11 ARM64 VM. GitHub's `windows-latest` runner passes all of these: the VM differs from it,
and each difference is one a real person's Windows machine can have too.

How the VM differs from the runner (found so far):
- the suite is started over ssh (SSH_* variables set; the console speaks cp1252);
- its clock is not UTC (Pacific time);
- long paths are off (the 260-character MAX_PATH limit applies), and its temp folder is deeper;
- `python3` on PATH is the Microsoft Store stub (exit 9009), not Python;
- Python is x64 under emulation: slower.

The work:
1. The full log of the run is `~/.brindle-vm/gate-run-2.log` on this Mac (not in the repo: it
   holds the VM account's name). Read the failures of your group there.
2. Find each failure's cause. Reproduce it on the Mac where you can (set the variable, the time
   zone, shorten the limit); reproduce on the VM where you can't.
3. Fix at the root. Where brindle itself would fail for a person on such a machine, fix the
   product and keep the test as it is; where only the test assumed the runner, fix the test.
   Do not skip a test, and do not xfail one.
4. Verify on the VM with your group's tests only:
   `python3 scripts/winvm_run.py . -- uv run --no-sync python -m pytest -q -p no:cacheprovider <tests>`
   Commit first: it copies HEAD's files into this checkout's own folder on the VM.
   Report passed, failed and skipped for each file, before and after.

Rules for the VM. It is a person's machine with their own brindle session running on it:
- use it only through `scripts/winvm_run.py`, which keeps to this checkout's folder (C:\bw\<id>);
- install nothing, change no system setting (long paths included), touch nothing outside that folder;
- never stop a process you did not start; leave the installed brindle and its sessions alone;
- run only your group's tests there, never the whole suite (the supervisor runs that, once).

Rules for the repo: write `<user>` for the VM account's name everywhere, and commit nothing from the
log; no added line may match `sleep`, `retry` or `timeout.*=.*[0-9]+`; a new process starts only
through `brindle.spawn`; never put BRINDLE_AGENT_ID, --mcp-config or mcpServers in a shell command
line; do not push (the supervisor does); do not edit `.github/workflows/ci.yml`.
