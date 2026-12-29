# Local model in Workers & providers

## What exists

- The desktop Providers section has row, busy and error treatments. Provider installs already use daemon jobs that survive tab changes. Those endpoints install provider CLIs. The daemon has routing reads and writes, but no managed local-runtime status, setup or removal endpoint.
- Managed setup selects the bundled model for the machine, resolves any custom GGUF and adapter, checks settings and available RAM, installs missing files, and waits for the selected configuration to become reachable. The starter model needs 16 GiB of physical RAM and is about 3 GB. From 32 GiB the preferred model is about 19 GB, including on the 48 GiB example. Managed setup requires Apple silicon macOS. Custom weights bypass bundled-model selection by RAM and still face the free-memory check. The CLI’s Ollama picker is a separate path.
- Downloads report throttled progress for each file through a text callback. Percent is available when the file size is known. A completed transfer still needs verification, and the engine may need extraction. Another attempt can reuse verified files and resume a compatible partial transfer. Setup has no cancellation hook.
- CLI setup starts the runtime without saving routing. The worker picker saves a Light model pick after successful setup and rechecks the selection, policy and saved pick. Effective routing also depends on repo and agent rules, settings, and readiness. An unavailable pick can fall back to ordinary routing, whose providers must be usable.
- CLI status reports file presence, logical bytes and the recorded server state. Removal covers verified managed downloads, including engine and models, with protection for selected custom files. It refuses a running recorded server or contended locks and rechecks after confirmation. Idle server cleanup runs through existing session lifecycle paths.

## Desktop work

- Add a Local model row in `app/src/screens/Settings/SettingsScreen.tsx` and typed requests in `app/src/api/`. Hold job state above the tab as in `app/src/store/providers.tsx`. Keep the last confirmed state on read failure and refresh on return to the screen. The preview selector in the mockup supplies example daemon responses.
- Add typed status, setup job and removal operations in `src/brindle/daemon/`. Update `src/brindle/daemon/schema.py` and regenerate `src/brindle/daemon/api-schema.json` and `app/src/api/schema.ts`.
- Extend `src/brindle/native/runtime.py` with structured per-file byte counts and verification events. Extend `src/brindle/local_setup.py` with preparation and launch phase events and stable failure codes alongside human-readable reasons. Keep the CLI text output. Show indeterminate progress when the total is unknown or work is in a non-download phase. Confirm model download size or custom GGUF use up front. Cancel closes confirmation. Try again reuses usable files on disk.
- Extend `src/brindle/native/manage.py` with structured inventory and recorded-server status. Split removal into a plan and an apply operation that use the existing verification and locking. Apply must recheck server state and file identities against the confirmed plan. Keep the CLI confirmation flow using both operations.
- Keep setup and routing opt-in separate. Use the `worker_models.py` policy check in project context before offering or starting Set up or Turn on. Follow `picker.py` to recheck policy, selection and readiness before conditionally saving the managed `routing_light` pick. Turn off clears only that pick for future dispatch. If Light routing is already configured, direct the person to Agents. Keep eligible cleanup available under a routing override, disabled runtime settings or policy refusal.

## Risks to cover

- Setup and removal can span requests. Deduplicate in-flight operations, recheck the confirmed selection and routing before committing, and preserve edits from Agents or the CLI. Return changed state when a confirmation is stale. Use the existing setup and inventory locks.
- A server can stay running after Turn off, including when another local profile uses it. Refresh recorded status and leave removal blocked until the server stops. Show removal only when eligible files are present and keep the engine’s refusal authoritative at confirmation. Re-read inventory after an error because removal can partially succeed. Model size and logical file bytes are approximate storage information.
- Surface the actual failure stage and reason. Low free RAM can block setup before any download, including with custom GGUF files. Cover unsupported platform, no fitting bundled model, policy refusal before setup, policy or routing changes during setup, config/read errors, interruption and server start during removal in focused daemon and desktop tests.

## Daemon routes (added)

All under `/v1/local-models`, in `daemon/routes_local_models.py`, behind the daemon's usual guard.
Typed calls are in `app/src/api/client.ts`; shapes are the `Local*DTO`s. `repo` is optional except
where noted, and only judges the org's policy and shows that repo's overrides.

| Method and path | Takes | Answers |
| --- | --- | --- |
| GET `/servers` | | the usual ports, with `installed` and `code` |
| POST `/servers/check` | `url`, `confirmed` | server |
| POST `/servers/tool-test` | `url`, `model`, `confirmed` | job → `LocalToolTestDTO` |
| GET, POST, DELETE `/saved-servers` | POST `url`, `confirmed`; DELETE `base_url` | kept servers |
| GET, POST `/saved` | POST `url`, `model`, `sizes`, `repo`, `confirmed`, `context_tokens` | saved models |
| DELETE `/saved/{profile}` | `?repo=` (required) | |
| GET `/runtime` | `?repo=&model=` | status |
| GET `/runtime/models` | | every model with per-model running facts |
| POST `/runtime/models/{model}/stop` | | `stopped` |
| GET, PUT `/runtime/settings` | PUT `changes` | settings |
| GET `/runtime/job` | | `job` or null |
| POST `/runtime/job/{id}/cancel` | | job |
| POST `/runtime/setup` | `offer_id`, `model`, `repo` | job |
| POST `/runtime/download` | `model`, `repo` | job |
| PUT, DELETE `/runtime/routing` | PUT `offer_id`, `model`, `size`, `repo`; DELETE `size` | |
| POST `/runtime/removal-plan` | `model` (none: everything) | job → `LocalRemovalPlanDTO` |
| POST `/runtime/remove` | `plan_id` | |

- The tool test and the removal plan answer 202 (they can outlast a request): `job.done` carries
  the result, `job.failed` the refusal code.
- Setup and download progress arrives as `local_models.job` events (`payload.job`); read
  `/runtime/job` on load.
- File picker: `pickFile(title, ["gguf"])` in `app/src/api/open.ts` (app only; a browser tab has none).
- Turn on: the existing `PATCH /v1/config`, scope `user`.
- Not exposed: which setting is wrong when `settings` refuses. The engine gives a sentence only.
- `DaemonError` keeps a refusal's code and message, not its extra fields (`host`, `size`, `agents`,
  `profiles`).
