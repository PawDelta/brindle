# Local models in Workers & providers: what the screen needs from the API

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
