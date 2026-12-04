# The native loop as supervisor

Today brindle's own model loop (`src/brindle/native/`) runs workers only:
`NOT_SUPERVISOR = ("native", "subagent")` in `src/brindle/providers.py`. A
CLI supervisor gets three things the loop lacks: brindle's tools over MCP, a
status brindle can read, and a way to tell autopilot its turn ended. This
note says how the loop gets each, so New session can start a supervisor on
any API key, cloud route (Bedrock, Vertex) or local model.

Any route a native worker can use can lead: an API key, a keyless local
server (Ollama, LM Studio, llama.cpp) or a Bedrock/Vertex route on the
machine's cloud sign-in. Excluded alongside them: subscription logins, which
stay in their vendors' CLIs. A profile whose key is a subscription token
(`subscription_token_problem` in `profiles.py`) can't lead a native session,
as it can't run a native worker today.

## How a CLI supervisor gets them today

| Need | CLI supervisor | Native supervisor |
| --- | --- | --- |
| brindle's tools | `brindle mcp` (`mcp_server.py`), started from `providers.mcp_server_spec`; `_Server` filters the list and refuses per role (`coordinator.refusal`) | MCP client of the same server (below) |
| Messages | `prompt-submit` hook marks the person speaking (`autopilot.user_spoke`); mail arrives through the waiter (`wake.py`), the inbox socket or a typed paste | the runner pops the queue between turns; the loop drains it between model calls (`NativeAgent._drain_inbox`) |
| Turn end | Stop hook → `agents.handle_hook("stop")`: `tasks.sweep`, `supervisor_state.on_turn_end`, `autopilot.on_stop` nudge; Codex: `codex-notify` does the same and sends the nudge as a message | `end_turn` after each `NativeAgent.run` |
| Status | hooks set `processing` / `idle` / `waiting` | the loop's `on_status` writes it, as for native workers; the sidebar and app read the agent row and the native events transcript |
| Permissions | the CLI's `--permission-mode` (profile, else `claude_permission_mode`), hooks route asks to the app | `Permissions` plus the shared policy and app holds the worker runner already uses |

## Design

**Tools: an MCP client, not in-process calls.** The supervisor connects to
`brindle mcp` with the spec `mcp_server_spec(agent_id)` gives a CLI, through
the SDK's `mcp.Client` on an event loop in its own thread (the loop is
synchronous). That keeps one source of truth: the same tool list and schemas,
`coordinator.refusal`, the visuals filter, `_answer`'s release of queued
tasks only after the reply is written, async `handoff`/`assign`, and the
server's in-place upgrade. In-process calls would skip all of that or
duplicate it. Each listed tool becomes a `Tool` under the server's own name
(no `mcp__brindle__` prefix, like the worker's in-process tools).

**Messages: chat ingress and drain, with provenance.** Today the app's chat
refuses a headless agent (`chat._live_agent`). A busy agent's message goes to
the desktop outbox (`chat.enqueue`, through the `_ready` gate) and is released
by a pane paste at turn end. A native supervisor needs neither the outbox nor
the paste, because its runner drains its inbox mid-turn. So `chat.send` and
`chat.deliver` branch for a headless native supervisor first, before `_ready`
and the shared `_deliver`. The branch keeps the live-agent (not closed) and
identity-lock checks, then calls `queue_person_message` whether the agent is
idle or busy. That queues the text (attachments already
materialized into file references) with sender `PERSON_SENDER`. Worker mail
carries the worker's id, and brindle's own notices and reminders carry no
sender, so only `PERSON_SENDER` is the person. The runner claims one message
per turn (`take_turn_input`); the loop's `inbox` callback is `drain`, which
claims through the same function mid-turn. The claim is atomic
(`DB.pop_pending`), and a person's message runs `autopilot.user_spoke` and
`visual_offers.person_spoke` at its claim, so it reaches them exactly once on
either path. An internal notice can never clear a blocked goal.

**Turn end.** After each turn `end_turn` does the interactive half of the
Stop hook: clear unanswered permission requests, `tasks.sweep`,
`supervisor_state.refresh`, then `autopilot.on_stop`. A "block" reason is
queued as the next turn's message, and never a second time while the first
is still unread (checked in `end_turn` itself, not left to `on_stop`'s
cooldown), so the runner picks it up next, as the Codex path does. No restart
past the context threshold: the loop already folds its own context.

**System prompt.** `agents._profile_for` already composes the supervisor's
prompt (supervisor rules, autopilot guide, delegation rule, code map, other
sessions, visuals). `system_prompt` adds a native supervisor note in place of
the worker's `runner.NATIVE_NOTE` (no `report_result`; the person reads this
chat; end the turn to wait for workers, whose results arrive as messages)
and `DELIVERY_NOTE`.

**Permissions.** Every tool the server listed is allowed (the server refuses
on its own); everything else goes through `Permissions` with the profile's
`permission_mode`, else `config.claude_permission_mode()`, and its
`allowed_tools`, then the shared policy (`runner.permission_decision`) and
the app hold (`runner.ask_app`), exactly as for native workers. With no
parent, nothing is told to a supervisor: the person answers in the app.

**Launch: one resolved profile.** `agents._with_supervisor_choice` copies only
provider, model and effort from the owner's choice, so a native choice's
endpoint (base_url, api, api_key_env, region, project, local,
context_tokens) would be lost. `supervisor_profile` carries it whole. The
choice is resolved and validated once, and what was validated is what runs:
its routing itself is handed on, not its name, so nothing reloads the
profile file.

1. `service.sessions.start` resolves the choice (`agents.supervisor_choice`)
   where it now resolves only a provider string, and checks it with
   `supervisor_problem` in place of the CLI preflight (which looks for a
   binary). It passes the validated `Profile` down through `launch` to
   `agents.spawn`.
2. `agents.spawn` calls `record_choice` on the new row before the launch,
   deferred or not. That stores `ROUTING_FIELDS` (provider, model, effort,
   api, base_url, region, project, the *name* of the key's variable, local,
   context_tokens) as JSON in `CHOICE_MARK`. No credential value is stored.
3. `agents._with_supervisor_choice`, for a native supervisor, returns
   `chosen_profile`: the supervisor profile with the recorded routing. It
   doesn't call `supervisor_choice` again, and it reads no profile file, so
   an edit or deletion of the chosen profile after preflight changes
   nothing for this session. The next session validates the new version.
4. The runner is another process (`brindle _native <agent>`):
   `runner._run_native` gets its profile from `agents._profile_for`, which goes
   through step 3, so it runs the same recorded routing.
5. Credentials: `agents._window_environment` builds the pane's credential
   names from `secrets.agent_credentials`, which reads the *base* profile's
   `api_key_env`. A custom key named only by the chosen profile would never
   reach the stored-key lookup (`keystore.pane_keys`). So it calls
   `credential_names` instead: for a native supervisor, the recorded
   variable's name through `secrets.provider_credentials`. The deny and scrub
   rules after it (`pane_auth.deny_names`, org keys, env_allow) apply
   unchanged. Cloud routes use the machine's sign-in environment, which
   `brindle login` sets up. A key or sign-in that is gone by then fails in
   `runner.endpoint_for`: the runner exits 2 and the session shows the error,
   as for workers.

## Change needed in `src/brindle/providers.py` (held by another session)

- Move `"native"` from `NOT_SUPERVISOR` to `SUPERVISOR_PROVIDERS`, and fix
  the comment above them.
- `unusable("native", env)`: today it returns None (no binary). It should
  stay None; the profile check lives in `supervisor.supervisor_problem`,
  called by session start and the picker.
- `Native.command` stays a refusal; launch goes through `runner = "_native"`.

## Parts (one worker each; stubs in `src/brindle/native/supervisor.py`)

| Part | Stub | Also touches | Test |
| --- | --- | --- | --- |
| 1. tools | `SupervisorTools` | `native/tools.py` (Tool only) | `test_supervisor_tools_lists_and_calls_brindle_tools` |
| 2. delivery | `PERSON_SENDER`, `queue_person_message`, `take_turn_input`, `drain` | `chat.py` send owner (`send` and `deliver`: a headless native supervisor branch ahead of `_ready`, `enqueue` and `_deliver`, keeping the live and identity checks), `native/runner.py` `_drain` region | `test_only_the_persons_message_unblocks_autopilot_once` |
| 3. turn end | `end_turn` | none (calls `tasks`, `supervisor_state`, `autopilot`) | `test_turn_end_queues_one_nudge_however_often_it_is_due` |
| 4. prompt | `NATIVE_SUPERVISOR_NOTE`, `system_prompt` | `native/runner.py` next to `NATIVE_NOTE` | `test_system_prompt_is_the_supervisors_not_the_workers` |
| 5. permissions | `supervisor_permissions` | `native/permissions.py` `Permissions.decide` | `test_supervisor_may_call_every_brindle_tool_but_not_everything` |
| 6. launch | `CHOICE_MARK`, `ROUTING_FIELDS`, `record_choice`, `chosen_profile`, `credential_names`, `supervisor_profile`, `supervisor_problem`, `run_supervisor` | `service/sessions.py` `start` (provider and preflight steps), `launch`, `preflight` and `supervisor_provider`; `agents.py` `spawn` (record before launch), `_with_supervisor_choice`, `_window_environment` (its `agent_credentials` call); `native/runner.py` `_run_native` (hand `mode == "interactive"` over), `cli.py` `new`/`start` refusal, `picker.supervisor_rows`, `pro/team_policy.py` `CLI_NAMES`; `providers.py` as above, after its holder merges | `test_api_key_local_and_cloud_profiles_can_lead_but_not_a_subscription` |

Parts 1 to 5 are independent. Part 6 depends on all of them and on the
`providers.py` change; it also adds the one end-to-end test (a scripted
endpoint drives `run_supervisor` through an `assign` and a nudge). Tests live
in `tests/test_native_supervisor.py`, each `xfail(strict=True,
raises=NotImplementedError)`. Delivery's also allows the `ServiceError` that
`chat.send` raises for a headless agent today. A part's worker drops its
marker with its stub.
