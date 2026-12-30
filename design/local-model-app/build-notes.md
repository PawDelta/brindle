# Local models in Workers & providers: what the screen needs from the API

> Historical design notes. The implementation has since shipped; statements below
> describe the proposed API and UI at the time this document was written.

The mock is `direction.html`; its preview box (bottom left) steps through every state.
The functions are in `src/brindle/native/local_models.py`. No daemon route calls them on
this branch, and the app's Settings screen has no local models section yet.

## Already there: wrap in routes and a schema

| On the screen | Function |
| --- | --- |
| brindle local row, model list, task tags | `runtime_status()`, `runtime_models()` |
| Download | `start_download(model)` |
| Start | `start_setup(offer_id, model=...)`: fetches the engine if missing, then loads the model |
| Progress bar, "Checking…", "Starting…" | `SetupJob` (`phase`, `received`, `total`) through `on_change`, as a daemon event; `setup_job()` on load |
| Delete one model, Remove all downloads | `plan_removal(model or None)`, then `remove_downloads(plan_id)` |
| Server settings, own model file, LoRA | `runtime_settings()`, `save_runtime_settings()` |
| Ollama, LM Studio, llama.cpp rows | `find_servers()` |
| Another server | `check_server(url, confirmed=...)` |

## Missing: needed before the screen can be built as drawn

1. **Stop a model.** Nothing stops a server on request; brindle only stops one itself once no
   session uses it (`serve.stop_unused`). Add a stop for one model that refuses while an
   agent works on it (`serve.hosts_in_use`). Without it, leave the Stop button out.
2. **Per-model running facts.** `Inventory.memory` is one total. The row needs, per model:
   memory held, whether it is starting, and how many agents use it. The Start refusal needs
   two numbers (free now, and needed), not only `code: memory` with an English sentence.
   Needed is file sizes + a 4 GiB margin on this branch; context is added on
   `feat/local-models-multi`, which is what the mock shows.
3. **Is a runtime installed?** `find_servers()` knows only "answered with models" or a
   `problem` sentence. Add `installed` (true, false or unknown) and tell apart: nothing
   answers, something else answers, a key is asked for (401). While `installed` is unknown,
   show one "Not found" row with the install steps.
4. **A saved "Another server".** Nothing stores a server, only a model (`save_model`). Add a
   saved list, or derive Connected from `saved_models()`; Remove is then `forget_model` for
   each, which can refuse (`still_routed`, `extended`) and needs an error line.
5. **Why a download stopped.** Only `code: model` and a sentence. The copy needs three
   causes: interrupted (the part is kept), checksum mismatch (the part is discarded), disk
   full. There is no free-disk check before a download and no way to cancel one.
6. **Jobs don't survive a daemon restart** (`_job` is in memory). After one, a stopped
   download is `installed: false` with `on_disk > 0`: the "Partly downloaded" row.
7. **Choosing a file.** The app has a folder picker only (`app/src/api/open.ts`). It needs a
   file picker that returns an absolute path. A refused file comes back as `invalid_settings`.
8. **Turn on.** A turned-off runtime is `local_models` or `local_runtime` set to false in the
   person's settings; the button is the existing config PATCH.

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
## What the screen must respect

- **One job at a time.** A second download or start is refused as `busy`; deleting is refused
  while a job runs. The mock disables those buttons.
- **Row states from `refusal`:** `unsupported`, `disabled`, `policy`, `no_model`, `settings`,
  and `no_agent` when the status is asked for a model with no pick (download only).
- **A refusal doesn't hide what is there.** With `disabled`, `policy` or `settings`, the row
  keeps Manage and the panel only clears up: Stop for a running model, Delete and Remove all
  downloads while `removable` is true, no Download or Start. `removable` is null when the
  settings can't be read (they say which files are the person's own): then Stop only.
- **`settings` has two causes.** The settings can't be read, or they hold something unusable:
  an own file or LoRA that is gone, or a hand-edited option. The second keeps the normal
  row, says why in the panel and disables Start. The API should say which setting is wrong;
  today it is a sentence.
- **Confirmations are checked.** Start sends the `Offer.id` it showed; `changed` means read
  the status again. A removal plan works once; `changed` or `incomplete` means read again.
- **Deleting takes a moment.** The plan hashes the files (seconds for a large model), so
  "Checking the files…" shows before the question. `running` and `busy` come back at once.
- **Settings.** Context and agents at once apply at the next start. A change to threads,
  batch sizes, GPU layers, the LoRA or the own file changes what brindle asks the server
  for: a model already running gets no tasks until it is stopped and started again. Memory
  grows with (context + 8192) × agents at once. A repo may override context and agents at
  once (`overrides`).
- **Another server.** OpenAI-style API only. No key is sent. An address that isn't this
  machine must be https (`insecure_server`) and is confirmed first (`confirm_server`, then
  `confirmed=true`). Also `invalid_url`, `managed_server` (one of brindle's own ports) and
  `airgap`. A server that answers unusably (asks for a key, or no readable list) comes back
  with `problem`, a sentence: the screen needs a code to tell it from no answer.
- **A listed model may still be unusable.** `try_tool_call` decides, when it is chosen in Agents.
- **Not on this branch.** Several models at once, a port per model, Medium tasks, an agent
  for Qwen4 35B and the own file beside the built-in models come with
  `feat/local-models-multi`. Here the own file replaces the built-in models (so a missing
  one stops them too, where the mock stops only the own file), a model with no `sizes` can
  only be downloaded, and the memory check leaves context out.

## Checked outside the code

- `lms server start` and port 1234 are LM Studio's own; Ollama's context length is set in its
  app or with `OLLAMA_CONTEXT_LENGTH`, as `brindle doctor` advises; `--jinja` and `-c` are
  what brindle passes its own llama-server.
- Not checked on a current build: LM Studio's default context length and where its key
  setting is.

## For design to decide

- Stop is refused while agents work on the model. The other choice is a warning and a stop.
- brindle local shows no address: each model has its own port, behind brindle's key.
- The copy says "this Mac". On Windows and Linux only the four lower rows work.
