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
*effective* route is resolved and validated once, and that route is what
runs: the route itself is handed on, not a profile name, so nothing later
re-resolves it.

1. **Resolve the effective route once.** `service.sessions.start` (where it
   now resolves only a provider string) works out the route the runner would
   get: `agents._profile_for`'s whole composition. That is the owner's
   choice (`supervisor_choice` with `supervisor_profile`), the supervisor
   kind's effort and instruction overrides, managed models (refusal and
   `apply_profile`), and the newest and default model resolution.
2. **Validate it against the launch's own credentials.** Preflight runs
   before the agent row exists, so it builds the unsaved supervisor `Agent`
   the launch will insert, holding the route in memory.
   `launch_credentials(agent, ws, route, m)` runs the pane's own calculation,
   `agents._effective_window_env`, for that agent, workspace and managed
   models. That covers the inherited tmux environment, stored keys
   (`keystore.pane_keys`), `pane_auth`'s deny rules and an org's
   `deny_personal_keys`, the org's own key set after that denial, and the
   final scrub. It keeps only the credential names' values, in memory, never
   written. `supervisor_problem(route, credentials)` checks against those in
   place of the CLI preflight (which looks for a binary). So whatever the
   pane will hold passes, and nothing else does. (`runner.endpoint_for` reads
   `os.environ`, which only the pane has filled.) `managed_models.ORG_KEY_VARS`
   has no native pair today, so native panes get no org key yet. If the
   launch part adds one, preflight sees it with no change of its own.
3. **Record it.** The route goes down through `launch` to `agents.spawn`,
   which calls `record_choice` on the new row before the launch, deferred or
   not. That stores `ROUTING_FIELDS` (provider, model, effort, api, base_url,
   region, project, the *name* of the key's variable, local, context_tokens)
   as JSON in `CHOICE_MARK`. No credential value is stored.
4. **Run it as recorded, judged as recorded.** `agents._profile_for` gets a
   recorded-route branch for an agent with a `CHOICE_MARK`. It still composes
   the prompt, rules, guide and the kind's instruction overrides live. It
   skips every live routing step *and the early refusals tied to them*:
   `_with_supervisor_choice`, the routing fields (effort, model) of the kind
   overrides, managed `apply_profile` and the `managed_models.refusal` before
   it, the review launch's model, and the newest and default model. Then
   `chosen_profile` puts the recorded route on, and `route_refusal` judges
   that frozen route against *current* policy. It checks the route's own
   provider and model, not what its profile's name resolves to now:
   `RoutingPolicy.refusal` looks the name up (`_fields`), so an edited file
   could authorize a different model and a deleted one refuse a good route.
   `route_refusal` runs the routing policy's checks (provider, allowed models,
   allowed profiles) on the frozen fields, then `managed_models.refusal`.
   Because `apply_profile` was skipped, it also refuses a native model the
   managed config no longer lists. A refused route fails the launch
   (`AgentError`) and is never swapped for another. The runner is another
   process (`brindle _native <agent>`), and `runner._run_native` gets its
   profile from `_profile_for`, so it runs this.
5. **Credentials in the pane.** `agents._window_environment` builds the
   pane's credential names from `secrets.agent_credentials`, which reads the
   *base* profile's `api_key_env`. A custom key named only by the route would
   never reach `keystore.pane_keys`. So it calls `credential_names` instead:
   for a native supervisor, the route's variable name (held in memory at
   preflight, read from the record after) through
   `secrets.provider_credentials`. The deny and scrub rules after it apply
   unchanged. Step 2 ran this same calculation. Cloud routes use the machine's
   sign-in environment, which `brindle login` sets up. A key or sign-in that
   is gone by launch fails in `runner.endpoint_for`: the runner exits 2 and
   the session shows the error, as for workers.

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
| 6. launch | `CHOICE_MARK`, `ROUTING_FIELDS`, `record_choice`, `chosen_profile`, `route_refusal`, `launch_credentials`, `credential_names`, `supervisor_profile`, `supervisor_problem`, `run_supervisor` | `service/sessions.py` `start` (provider and preflight steps), `launch`, `preflight` and `supervisor_provider`; `agents.py` `spawn` (record before launch), `_with_supervisor_choice`, `_profile_for` (the recorded-route branch), `_window_environment` (its `agent_credentials` call) and `_effective_window_env` (called by preflight); `service/routing.py` `RoutingPolicy.refusal` (its checks shared with `route_refusal` by provider and model); `native/runner.py` `_run_native` (hand `mode == "interactive"` over), `cli.py` `new`/`start` refusal, `picker.supervisor_rows`, `pro/team_policy.py` `CLI_NAMES`; `providers.py` as above, after its holder merges | `test_api_key_local_and_cloud_profiles_can_lead_but_not_a_subscription` |

Parts 1 to 5 are independent. Part 6 depends on all of them and on the
`providers.py` change; it also adds the one end-to-end test (a scripted
endpoint drives `run_supervisor` through an `assign` and a nudge). Tests live
in `tests/test_native_supervisor.py`, each `xfail(strict=True,
raises=NotImplementedError)`. Delivery's also allows the `ServiceError` that
`chat.send` raises for a headless agent today. A part's worker drops its
marker with its stub.
