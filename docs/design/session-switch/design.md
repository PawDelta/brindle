# Switch a session's provider

A person chooses a provider once for the supervisor, its workers across all attached repositories, and subsequent routing in that session. Returning to the original provider uses the same action. The quota Inbox keeps its existing behavior for ordinary sessions.

## Person's flow

1. Open **Switch provider…** in the supervisor's session ⋯ menu. GET `/v1/sessions/{root}/switch-provider` returns `{targets, workers}`. Each target identifies its provider, installation and sign-in status, remaining percentage (null when unknown), per-token billing and whether it is current. Use the supervisor's effective connection, policy and quota window. Keep unavailable and current choices disabled. Show the worker count before submission. See the [approved inline form](mock.html).
2. Selecting a provider and pressing **Switch** submits the provider, the displayed billing choice and its revision. The CLI accepts a named provider. A supervisor using the MCP tool receives its acknowledgement before a detached helper starts the switch. A cancelled acknowledgement leaves the session running.
3. Claim the source and check its identity, policy and billing revision. Pause the supervisor and its descendants with the ordinary session pause. Check the recorded statuses, panes and processes before creating a successor. An unfinished external subagent also counts as running because Brindle cannot stop it. If an agent is still running, report its ID, release the claim and leave the stopped members paused. The person can resume them.
4. Stage a paused supervisor in the same checkout and pin it to the chosen provider. Transfer its goal, milestone kinds, queues, workers and attached repositories. Each worker keeps its ID, task, worktree, queued messages and milestone. Select an eligible target profile for each worker that needs to move, preserving its role and checking the task's files and actor. Clear provider-specific conversation references for moved workers.
5. Resume the successor and its workers. Check the resolved launch identity against the approved billing route before opening each new pane. The UI follows the new supervisor and displays the completed worker count. Workers already on the target do not increase that count.

## Claims and recovery

The source supervisor's ID keys the switch claim in `session_switches`. Repeated requests share the winning choice and successor. The transfer transaction records when the new supervisor has taken ownership. The worker routes and count commit together before resume. An interrupted resume can continue from those routes, using the normal resume machinery to recognize existing panes. A completed request returns the recorded result.

After an interruption before transfer, a new switch checks that the source still owns the session. It releases the untransferred claim and quarantines any abandoned staged supervisor with its handoff prompt. After transfer, the receipt stays open until every intended member has resumed or finished. A missing checkout is reported by agent ID and can be restored before replay. If launch billing changes, selecting the destination again with a fresh billing preview authorizes the pending launches. Restoring the originally approved credentials and resuming normally can also complete the receipt.

The session is paused for the whole switch, so a message sent meanwhile is queued rather than refused. It moves with the work, or stays with the source if the switch fails. A message sent to the source afterwards goes to its successor.

The provider pin follows the current supervisor through a branch handover. Assignments, queued tasks, reviews and quota replacements resolve it through the caller's current root. Choosing another provider, including the original one, starts another manual switch from that root. Manual switches use no quota hops and create no automatic return offer.
