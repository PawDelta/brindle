# Jobs

A job is a command an agent is waiting on, with an owner, a process group, captured output, an expected duration, and a health state. Brindle can wake the owner when a job finishes or needs attention. The daemon owns the process for jobs started through `run_job`.

## 1. Daemon-spawned `run_job`

### Provider support

| Worker | Can call the tool? | What governs its own shell today? |
| --- | --- | --- |
| Claude Code | Yes, via the existing stdio server in `--mcp-config`. Brindle already allows its MCP namespace. | Claude Code Bash permissions and hooks, plus its Bash sandbox when enabled. |
| Codex | Yes, via the existing `mcp_servers.brindle` configuration. Brindle sets the server's tool approval mode to `approve`. | Codex's shell environment policy and effective permissions profile, plus PreToolUse and PermissionRequest where configured and trusted. |
| Gemini via Antigravity (`agy`) | Yes, via workspace MCP config. `antigravity.install` installs brindle and marks its visible tools eager. | Antigravity's terminal sandbox when enabled, plus brindle's PreToolUse integration when configured. |
| Standalone Gemini CLI (`gemini`) | Its client supports MCP, but this checkout has no standalone Gemini CLI launch wiring. | The CLI's own tool policy and optional sandbox. Standalone support needs registration and an authenticated caller binding. |

This is interoperability evidence from current registrations, not a live test of a new tool. The execution test must cover each integrated client. Reviewers keep Codex's default approval mode per decision 7448849c. [Claude and Codex registration](../../src/brindle/providers.py), [Antigravity registration](../../src/brindle/antigravity.py), [Gemini CLI MCP](https://geminicli.com/docs/tools/mcp-server/).

### Environment, directory and sandbox

- **Environment.** An ordinary daemon child inherits the daemon's environment unless the launcher replaces it. The worker's shell may have a different `PATH`, profile values, tmux environment, provider shell overrides, and shell-local exports. The MCP server spec expressly supplies agent identity plus optional brindle home and socket names. It supplies no snapshot of the worker's shell. Build a clean job environment from trusted workspace launch data and the worker's effective environment restrictions. Pass the workspace's non-secret service and cache settings and only explicitly permitted job variables. Exclude provider credentials, daemon secrets and arbitrary environment overrides. Report missing dependencies by name, without logging environment values. [MCP server spec](../../src/brindle/providers.py), [effective pane environment](../../src/brindle/agents.py), [workspace environment](../../src/brindle/workspaces.py).
- **Interpreter and tools.** Resolve the executable against the approved job `PATH` before authorizing the launch. Prepend the owning worktree's `.venv/bin` where it exists and the launch policy permits it. No login shell or activation script runs. Projects that require `VIRTUAL_ENV`, a toolchain shim, proxy settings or an authenticated registry need explicit launch configuration. Keep Codex's documented `python -m pytest` workaround. The sandbox-related macOS `uv` failure can still matter for a sandboxed job. In this spike, the plain shell `python -m pytest --version` failed with `No module named pytest`, while naming the Python interpreter in an existing uv cache build environment returned `pytest 8.3.3`. The two targeted tests passed in that environment. This verifies interpreter selection on this host. [Codex venv configuration](../../src/brindle/providers.py).
- **Working directory and stdio.** Default to the owner's database-backed worktree root. Accept a worktree-relative subdirectory after canonical resolution and confinement, checking it again at launch. Use argv, closed stdin, and captured stdout and stderr. Shell aliases, implicit shell expansion, interactive prompts, and commands depending on a PTY can behave differently. Prefer documented noninteractive reporters and set buffering options per tool when needed.
- **Sandbox.** A daemon child runs with the daemon's privileges until the launcher actually puts it in a sandbox. Claude's Bash sandbox, Codex's effective shell permissions (including credential read denies and cache/Git write exceptions), and Antigravity's terminal sandbox are applied on their own execution paths. Neither copying `cwd` nor calling `spawn.start` applies them. `autopilot.run_check` provides an ownership precedent (`start_new_session=True` and `_kill_group`), but its shell execution, inherited environment, and automatic termination on cancellation or overrun belong to milestone checks. [Check runner](../../src/brindle/autopilot.py), [process start](../../src/brindle/spawn.py), [Codex permissions](../../src/brindle/providers.py), [Claude Bash sandbox](https://code.claude.com/docs/en/sandboxing), [Antigravity CLI](https://antigravity.google/docs/cli/reference).

### Admission rule

**Start a job only when both its command is allowed for this worker and the executor can enforce an OS boundary at least as restrictive as the worker's effective policy.** This includes read and write access, network, IPC and inherited handles. Where provider settings are unavailable or cannot be translated with confidence, refuse the daemon launch and point the worker to its native shell. Ship support per provider and platform only after the corresponding enforcement tests pass. MCP registration alone is transport support.

Use a dedicated Unix-socket route patterned on permission holds. Bind the request to the actual live caller using verified peer identity and session ancestry. Cross-check the owner and workspace against the current agent and profile. Ordinary app routes deliberately reject agent callers. Keep job execution credentials and approval state out of worker-writable files. If the route cannot reliably establish identity, refuse the request. Keep the same authorization at the daemon whether the request came through the MCP adapter or from a local socket client. [Daemon auth and peer checks](../../src/brindle/daemon/auth.py), [permission hold routing](../../src/brindle/permission_routing.py).

Evaluate the **underlying executable, exact argv, resolved cwd and permitted environment** as a command, independently of MCP tool approval. Reuse the shell command policy with a lossless argv representation, including applicable organization, person, repository and profile rules, allowed-command grants and session decisions. Explicit denies win. An ask uses existing permission routing, bound to the exact launch and consumed at most once. With no explicit applicable allow or approval, refuse. V1 supports a single executable and disallows shell command strings, shell wrappers and provider escalation flags. A permitted test executable can still run checked-in code, package scripts, or other subprocesses, so command matching and canonical path checks are insufficient without confinement. Check again at launch if approval, session or policy changed. [Command decisions](../../src/brindle/permissions.py), [Codex hook coverage](../../src/brindle/codex_hook.py).

Intersect approved runtime write roots with the effective `write_scope` for worktree writes. Allow required cache writes only through separately permitted roots. Current `write_scope` hooks cover selected file tools, and the diff gate only sees changes that reach Git. Keep that gate, and require a runtime representation of the scope before launching a scoped job. If the platform cannot express a glob with safe directory grants or an equivalent mediated filesystem, refuse. Apply the same fail-closed rule to effective read denies and any enforceable network or credential restrictions. Passing an OS sandbox confinement test only proves the boundary tested. [Existing guardrails](../../src/brindle/guardrails.py), [diff check](../../src/brindle/rule_checks.py).

## 2. Progress and health

Track process lifecycle separately from health. For a running job, the first progress window starts at launch. While waiting for the first signal, show `starting`. Once there is progress, the job is healthy only while both `now - last_progress_at < progress_window` and `now - started_at < expected_duration`. Record both reasons if both limits are breached. An overdue job remains overdue when new output arrives. Record zero exit status as success and a nonzero status or signal as failure, independent of health. CPU, log byte counts and repeated messages never advance the health clock.

Feed incremental output into a command-specific parser selected at launch, with a generic fallback. Decode incrementally, strip terminal formatting, handle carriage-return updates, and retain partial records. Use a high-water value for structured counters and one set of distinct normalized line fingerprints per job. When a recognized marker repeats or moves backward, suppress its generic fallback. Keep a bounded line fingerprint set and stop treating further generic lines as progress if capacity is exhausted. Preserve trusted structured marker handling. Reset a per-phase counter only on a recognized new phase, with a phase identity that cannot be refreshed by replaying old progress.

| Output | Signal in the prototype | What the signal misses or overcounts |
| --- | --- | --- |
| pytest `-q` | Higher bracketed percent, or a growing partial run of result characters across chunks | Short runs can emit one line only at exit. Equal-length rows without percentages cannot establish new progress. A partial-dot high-water is conservative across wrapped rows. |
| pytest verbose | Higher percent on completed test lines. Generic distinct lines also work for reporters without a percent. | A collection phase or one long test can be quiet well past the window. Interleaved workers or counters that restart can undercount until a new high-water. |
| Jest and Vitest | First reported result for a suite path, ignoring elapsed time and tested count on a repeated suite | Use run-once reporters. Watch mode and projects that reuse the same suite paths need explicit run and project identity. This does not parse every reporter. |
| cargo test | First completed record for a test name | Same test name across test binaries can undercount. Build output is generic, and long compile steps can be silent. Scope the parser to the test binary when that header is available. |
| npm install | Distinct line fallback for warnings and completion | npm can print almost nothing until completion. A warning or unique download error is evidence of new output and might say little about successful installation. |
| pnpm install | An increase in a resolved, reused, downloaded or added counter | Redraws and repeats are suppressed. Counter resets across install phases can undercount. Use an append-only reporter where possible. |
| Generic | First occurrence of each nonempty normalized line | A loop that changes a timestamp or an attempt number can look healthy until the deadline. A buffered program or quiet work eventually looks stale. Prefer an authenticated counter or meaningful phase marker when one is available. |

The [replay and benchmark](jobs-spike/probe.py) run from the worktree root with `python docs/design/jobs-spike/probe.py`. The first two cases use recorded pytest 8.3.3 output from `python -m pytest -q --confcutdir=docs/design/jobs-spike -p no:cacheprovider docs/design/jobs-spike/probe.py` and the same command with `-vv`. Both runs passed two tests. The remaining cases are representative fixtures for the listed reporters and edge cases. Each `+` indicates a chunk that advances progress. A `.` leaves the last-progress time unchanged.

```text
pytest -q (recorded): ++
pytest -vv (recorded): ++
pytest -q: ++++.
pytest verbose: ++.
jest: +.+
vitest: +.+
cargo test: +.+
npm install: +.+
pnpm install: +.+
two-line loop: ++..
quiet phase: +..
loop at 110s: stale; quiet at 80s/100s: healthy / stale
recent progress at deadline: overdue
```

The quiet phase sent a distinct line at 10 seconds and then went silent. At 80 seconds the last progress was 70 seconds old, inside the 90-second window. At 100 seconds it became stale despite the possibility that the work was still proceeding. Give known quiet phases a longer permitted window or instrument a marker based on completed work. A timer heartbeat by itself would classify a stuck job as healthy.

## 3. Expected duration and local history

Key by local repository identity, worktree-relative command directory, platform and toolchain group, plus versioned normalized argv. Replace canonical paths into the current worktree with stable worktree-relative paths. Normalize a known equivalent interpreter form only inside the same toolchain group. Preserve argument boundaries, order, selectors, build profile, parallelism, lockfile mode and other work-changing inputs. Drop only recognized presentation flags when their meaning is known for the executable. For example, pytest `-q` and `-vv` can share history, while `-k api`, `-n 4` and a different cwd get separate histories. Avoid general shell-string normalization. Keep the history key local and hash its canonical representation with a local key. Store redacted command displays and no environment values in history. Account for profile or other explicitly declared non-secret settings that materially change runtime.

Store recent successful samples in SQLite, keyed by the command key, with elapsed time and maximum interval between observable progress signals. Start with 15 minutes expected duration and a 90-second progress window for unseen commands. Allow bounded per-job overrides at creation, useful for known installs or quiet compilation. Limits trigger attention only. After five successful samples, use the nearest-rank 90th percentile of the last 20 durations with 25% headroom and a one-minute minimum. Derive the progress window independently from observed inter-progress gaps with 25% headroom and the 90-second floor. Include a successful run's opening and closing gaps. A successful silent run contributes its full length as a gap. Keep due times fixed for each run. Exclude failed, stopped, and unobserved samples, and age out samples older than 90 days. Invalidate or segregate history when a toolchain or work-changing configuration changes. Report the estimate source alongside the limit.

## 4. Claude Code background tasks

The verified `Stop.background_tasks` identifies in-flight tasks. The documented shell entries report task ID, status and a potentially truncated command. They have no process identity, group, exit code or output file field. The array can be absent when the registry is unavailable, and Stop is not emitted on user interruption. It can also be too late to observe initial output. An empty or missing subsequent snapshot cannot establish how a task ended. [Claude Code Stop schema](https://code.claude.com/docs/en/hooks#stop-input).

The Bash tool result's “Output is being written to” path is a potential output source if a structured result or transcript event provides a matching task ID. Treat the prose as version-dependent. Two copies of the same command make matching by text ambiguous. A file may disappear, be replaced, or contain stale output. Even an exact task-ID-to-path match cannot establish a signalable group and its identity. There is no live correlation sample in this spike beyond the supplied verification that the Stop field exists. If revisiting observation, require a per-session task ID, an authenticated hook or vendor result, and a file opened safely under the verified provider task directory, with identity rechecked on rotation. Use the vendor task controls for intervention unless an independent OS ownership proof is available.

**Steer workers to `run_job` on supported launches.** Leave Claude tasks under Claude's control in v1. `background_tasks` can later inform the waiting-state layer about an externally managed wait. Promote it to an adopted job only after an integration can identify a stable process group, authoritative completion and output, and a safe one-step stop.

## 5. Cost of checking jobs every 30 seconds

Measured 25 passes per row on Apple Silicon macOS. Each pass selects indexed active rows, opens a warm log, seeks to a per-job cursor, reads up to 4 KiB of new data, and evaluates health. It parses and batches cursor writes in one in-memory SQLite commit when there are bytes. Quiet rows seek to EOF. The fixture uses the same warm file for each logical job, with independent parser state and offsets. Timing excludes fixture setup.

```text
macOS-27.0-arm64-arm-64bit Python 3.9.7 SQLite 3.36.0
jobs  data  wall p50  wall p95  CPU p50 (ms)
   1 quiet    0.022    0.029    0.022
   1 4 KiB    0.113    0.122    0.112
  10 quiet    0.179    0.184    0.178
  10 4 KiB    1.061    1.098    1.058
 100 quiet    1.758    1.852    1.753
 100 4 KiB   10.554   10.820   10.552
1000 quiet   17.550   18.228   17.544
1000 4 KiB  107.555  109.499  107.450
```

At 100 jobs with 4 KiB each, p95 was about 11 ms. At 1,000 it was about 109 ms, and median CPU used about 0.36% of one core over a 30-second interval. These are warm-cache estimates. They omit durable database I/O, separate log inodes, daemon contention, wake delivery and OS process checks. An owned job should report exit through its watcher, with process identity rechecked on recovery or explicit kill. Keep live parsing off the daemon's request loop, batch SQLite updates, and cap reads per job and per tick. Timestamp observed output at capture so a parser backlog cannot make old data count as new progress. Check the production poller again with real log files and the daemon's database before relying on the estimate for sizing.

## Recommended design

1. `run_job(argv, cwd?, expected_duration?, progress_window?, request_key)` creates a pending receipt. The MCP transport confirms that it wrote the receipt before the daemon releases the launch off the reply path. A cancelled or disconnected request before that confirmation abandons the pending launch. Give reservations a bounded lifetime so a lost acknowledgement cannot leave a runnable job. Return the existing receipt for the same owner's request key and payload, and reject conflicting payloads. A failed launch is a terminal result with an owner notification. Add a status and bounded output-tail tool so the owner can retrieve results even if a wake is delayed. [Existing after-reply contract](../../src/brindle/mcp_stdio.py).
2. Launch in a dedicated process group via `spawn.start` inside the verified executor boundary. A small trusted wrapper owns the group identity and persists its exit status so the daemon can reconcile after restart. Keep that wrapper and its control channel out of job code's authority. Reserve and publish identity before job work starts. Persist only verified process identifiers, including boot and creation identity, along with a protected private log reference. Use a durable bounded spool or ring. When capture is capped, continue draining output and surface truncation. On restart, resume only from verified wrapper and log identity. If status cannot be proven, mark the job `lost` and wake the owner. Neither daemon shutdown nor a stale/overdue state issues a kill.
3. A launch alone does not put the worker into waiting state. When the owner elects to wait, register the wait and check terminal state in one transaction, so an early exit cannot strand it. Connect that wait to `agent_waits.job_id` and let `agents.agent_state()` derive the existing waiting state. Completion or loss resolves only the matching wait and wakes the owner with exit status or reason and the output tail.
4. At the first stale or overdue observation, persist a health incident and wake the owner once. If unresolved two minutes after that wake, wake its supervisor. If still unresolved five minutes after the supervisor wake, create a person-facing inbox item. Use durable delivery and an idempotency key per incident and recipient. Recovery from a stale-only incident or completion closes the incident and cancels future escalation messages. Persist the rung and its due time. Resolve an unavailable recipient as an unavailable rung and continue in order, with a missing supervisor or an unavailable owner recorded. Acknowledgement records receipt, while a fresh progress observation or terminal state resolves the incident. Only a stale-only recovery opens eligibility for a new incident on a later stall. Health observations and nudges never signal a process.
5. Offer one explicit **Kill job** action to an authorized person (and to the owner or supervisor only where policy grants it). At action time recheck caller authorization, live job ownership, group identity, and any active attachment or worktree facts required by the authorization policy. Record the request and have the live wrapper perform one group-wide termination operation against its own verified group or platform handle. The wrapper must guarantee the identity between check and signal. A cached numeric PGID or reconstructed `ps` match is insufficient. There is no scheduled TERM-to-KILL sequence. Repeated actions on a terminal job return its outcome. An unknown group has no kill action. Process groups alone do not contain descendants that can detach, so a platform that cannot contain the full job tree cannot claim reliable one-step termination.

### Data model

| Storage | Fields and ownership |
| --- | --- |
| `jobs` | ID, owner agent and workspace IDs, source (`owned` in v1), request key, command identity and redacted display, cwd, launch policy digest, launch receipt and process identity, private log references and cursors, observed start and last-progress timestamps, expected duration and window, lifecycle and health reasons, terminal timestamp and exit or signal. Unique owner/request key. Index live lifecycle and due time. Avoid persisting raw argv where it may contain credentials. |
| `agent_waits` | Use the waiting-state layer's existing `job_id` to reference `jobs.id`. Validate owner and live wait identity at registration and on resolution. Keep the job outcome in the job row. Retain referenced rows until waits and their history are eligible for removal. |
| `job_incidents` | Job and incident generation, current reasons, recipient rung, due and delivered timestamps, resolved timestamp, and wake delivery keys. Transition with the job under one transaction or use the existing durable inbox delivery as an outbox. |
| `job_duration_samples` | Command key and key version, completion time, duration, maximum progress gap, and sample provenance. Keep bounded local history independently of log retention. |

Use monotonic time for deadlines while running. Persist wall-clock observations and boot identity for restart. Upon clock discontinuity or lost observer state, surface uncertainty and reconcile from verified wrapper records. Keep the waiting-state migration on `feat/agent-waiting-state` as the dependency. At the inspected checkout (`d100e3be1`), `agent_waits` and `agents.agent_state()` were supplied by the task as in-flight contracts.

### Build tasks

| Task | Files | Test that proves it |
| --- | --- | --- |
| Authorize and confine one launch | `src/brindle/jobs_executor.py` (new), `spawn.py`, `providers.py`, `permissions.py`, `guardrails.py` | `tests/test_jobs_executor.py`: same safe command launches in the owner's cwd and interpreter. An otherwise allowed process and its descendant hit the effective write, read and network denials, and an unenforceable scope produces no process. Include organization deny and one-use approval coverage through real admission. |
| Reserve and launch through MCP | `src/brindle/mcp_server.py`, `mcp_stdio.py`, `daemon/auth.py`, `daemon/routes_jobs.py` (new), `db.py`, `jobs.py` (new) | `tests/test_jobs_mcp.py`: through the real transport, block receipt writing, cancel a pending call, then complete a separate successful call and repeat its key. Only the acknowledged command starts, once. Verify caller ownership at the real route, and smoke-call the tool in Claude Code, Codex and Antigravity with the policies they normally use. |
| Capture progress and learn duration | `src/brindle/jobs.py`, `jobs_progress.py` (new), `db.py` | `tests/test_jobs_progress.py`: use recorded chunks and a fake clock for split output, a repeating loop and an advancing marker that still becomes overdue. `tests/test_jobs_history.py`: successful samples affect an equivalent command while changed selectors and failed runs stay out of the sample set. |
| Connect waits and escalate | `src/brindle/jobs.py`, `agents.py`, `db.py`, daemon poller and inbox delivery | `tests/test_jobs_waits.py`: exercise real wait registration and completion in both orders, then fake-clock owner → supervisor → person escalation across daemon restart. Recovery suppresses later wakes and no health transition signals a process. |
| One-step kill and recovery | `src/brindle/jobs_executor.py`, `jobs.py`, `daemon/routes_jobs.py`, `app/src/screens/Session/SessionScreen.tsx`, `app/src/screens/Inbox/rowActions.tsx` | `tests/test_jobs_kill.py`: one authorized action stops a verified job group including its child. Change group identity or ownership between resolution and action and verify nobody is signaled. The session or inbox UI test proves one action sends the authorized request and refreshes terminal state. |

### Risks

- **Provider parity.** Native shell permission settings, effective sandbox rights and inherited environment can differ even on the same machine. The launch gate must be proven on each supported OS and CLI combination, with usable failure output and a native-shell fallback.
- **Process identity and cleanup.** PID reuse, a wrapper crash, or descendants escaping the group can make an apparently simple kill unsafe. Durable exit capture and a stable group handle are prerequisites for the action. OS resource quotas and daemon shutdown policy need platform-specific verification.
- **Noisy or quiet workloads.** Buffered output, real stalls that emit fresh lines, different reporters, and warm versus cold builds can all skew health or history. Show the precise observation that triggered the wake and keep escalation advisory.
- **Output and metadata.** Output can expose secrets, contain control characters, grow rapidly, and include text that looks like instructions. Scope read access, bound retention and byte rates, render as plain text, and keep command previews and errors redacted.
- **Delivery races.** A worker can finish a turn during registration, the daemon can restart between health and wake delivery, or a completed job can race with manual kill. Idempotent registration, durable pending actions, and final identity checks need coverage before adoption or automatic wake delivery.
