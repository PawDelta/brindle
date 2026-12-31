# Org policy for local models: brindle's runtime and members' own servers

Status: implemented in the engine. The org settings website rolls out separately. Contract:
[`org-local-models.contract.json`](org-local-models.contract.json). It is the
only copy of the policy cases: `tests/test_org_local_models.py` runs each
once (`test_contract_classify`, `test_contract`, and the older-engine rows),
and each row's `why` names the bug it catches.

## Context

Every model brindle's own loop runs, local or hosted, runs under engine
provider `native`. An org's `allowed_providers` therefore has one switch for
all of them: `check_assign` (`src/brindle/pro/team_policy.py`),
`Access.refusal` / `Access.allows_profile`, `serve._launch_policy` and
`local_models._allowed` / `save_model` all ask whether `native` is listed.

The website (`pawdelta-web`, `backend/pro_api/account_models.py`, `orgs.py`)
does not store `native`. It files a reported model with a `:` under `ollama`,
and brindle's catalog models (`qwen3.8-27b`, `qwen3.5-4b`, `qwen4-35b`) under
`other`. So an org that turns on "Open-weight (Ollama)" stores `ollama`, which
the engine never matches: every local model is refused. And the engine reports
only Ollama on port 11434 (`model_availability.reportable_models`), which the
website (`service.MODEL_REPORT_PROVIDERS`) accepts; it has no way to learn
about brindle's runtime or LM Studio, llama.cpp or a server on another machine.

The person chose separate switches: an admin allows or blocks brindle's local
runtime and members' own model servers independently.

## Trust model

An unmodified brindle enforces these controls on the member's own machine.
To keep launches fast, a per-file grant (`gguf-<sha256>`) uses the member's
private identity record and checks the file's fingerprint before launch.
On 31 Dec 2026 the person chose fast launches over hashing at every start
(about 10 seconds for a 17 GB model). While the daemon is running, it hashes
the file's bytes at background priority on its first watch pass after a
launch or reuse that depends on a per-file grant, every three hours
after that, and when a watch pass sees a change in size, modification time,
inode, or other fingerprint fields. This can catch a swapped file or a
hand-edited identity record after launch. If the bytes fail to match the
granted digest or cannot be read, brindle corrects or clears the identity and
stops the server. Settings uses the resulting identity when showing policy
refusals. Catalog models and files admitted under a catch-all grant are outside
this check. There is a window before the first check completes, and a file
swap reversed before a check can escape detection. Deliberate local tampering
that defeats the check, such as stripping the recorded grant from a server
record, remains out of scope, as does a modified brindle.

## Goals

- Two independent switches for local models, plus hosted API-key models kept
  exactly as they behave today.
- Stored policies keep meaning what they mean now.
- An admin can name the local models they allow, including a member's own
  model file and whatever a member's server serves.
- The website learns which local models members actually have.

Not a goal: a per-server allowlist (by URL). Server URLs are never reported.

## Proposed design

### Three kinds under `native`, three slugs

| Kind | Slug in `allowed_providers` | What it is |
|---|---|---|
| brindle local | `brindle-local` | brindle's llama-server on its reserved loopback ports (`runtime.MODEL_PORTS`, 11535-11538) |
| own server | `local-server` | any other non-hosted base_url: Ollama, LM Studio, llama.cpp's own server, vLLM, another machine on the network |
| hosted API | `hosted-api` | `native/cloud.CLOUD_APIS` (bedrock, vertex), known hosted API hosts such as OpenRouter, and Azure OpenAI, Azure Cognitive Services and Azure AI Foundry endpoints |

`native` stays a valid stored slug and means all three (see Compatibility).
The slugs fit the website's provider pattern (`^[a-z0-9][a-z0-9_-]{0,31}$`).

### Classifying a native profile

`team_policy.native_kind(api, base_url, managed_endpoint=None)` decides,
in this order:

0. `managed_endpoint` given and `base_url` equal to it (trailing `/` ignored)
   → `hosted-api`. This is the endpoint the org's own managed routing gives
   every native profile (`managed_models.apply_profile`: `m.codex.base_url`
   under `agent_setup`, else `m.config.endpoint`, e.g. Azure or a gateway).
   The org chose it, so it is hosted whatever its host, and it stays under
   "managed routing as now": turning own servers off never blocks it, and the
   own-server switch never allows it.
1. `api` in `cloud.CLOUD_APIS` → `hosted-api`, whatever the URL.
2. `serve.is_llama(base_url)` → `brindle-local`. This is exactly the test the
   runtime uses to claim its ports, so a URL with a query, a user name or
   another path is not brindle's runtime.
3. No `base_url` (the API's own host), a known hosted API host (such as
   `openrouter.ai`, `api.openai.com` or `api.anthropic.com`), or a subdomain of
   `openai.azure.com`, `cognitiveservices.azure.com` or `services.ai.azure.com`
   → `hosted-api`. Host matching ignores a trailing DNS root dot. The Azure
   client sends requests to the profile's `base_url`, so that host decides
   whether the endpoint is hosted. A member can use `api: azure` with their
   own server.
4. Anything else → `local-server`.

Rule 4 is deliberate: a URL brindle doesn't know is a server the member set
up, not a hosted API brindle vouches for. A company gateway at an unknown
https host therefore needs `local-server` (or `native`) to run. That is a
change only for policies that use the new slugs; a stored `native` keeps
allowing it.

Every path classifies the same thing: the profile **as launched**, that is
`managed_models.apply_profile(current(repo_root), profile)`, with
`managed_endpoint` the endpoint that applied. One helper does it,
`team_policy.profile_kind(profile, repo_root)`, which loads the managed routing once (as
`access()` already does), applies it, and calls `native_kind`. `Access`
carries `managed_endpoint` so a path holding an `Access` classifies without
reloading. `policy._profile_fields` returns the kind from this helper and
`AssignInfo` gains `kind`, so `check_assign`, the pickers, routing and the
runner (which already launches the managed-applied profile from
`agents._profile_for`) can't disagree: a worker admitted as `hosted-api` is
judged `hosted-api` at launch. The kind never comes from the model name.

### The decision

`Access.allows_native(profile, kind, model, file_id=None)` is the one
test every native path asks:

```
not error
and kind_allowed(allowed_providers, kind)
and local_model_allowed(allowed_models, kind, model, file_id)
and (allowed_profiles is None or (profile and _listed(profile, allowed_profiles, repo_root)))
```

The profile test is the one `allows_profile` and `check_assign` apply today,
moved inside so no path can forget it. A path with no profile (the report,
Settings lists of raw server models) passes `None`, which a profile list
refuses. `Access.allows_profile(profile, "native", model)` becomes a call to
`allows_native` with the kind and file id resolved from that profile.

`kind_allowed(allowed, kind)`: `allowed is None`, or `kind in allowed`, or
`"native" in allowed`, or (`kind == "local-server"` and `"ollama" in allowed`).
Nothing else; an unknown kind is refused.

### Compatibility

- A stored `native` still allows all three kinds. Lists saved today keep
  working, and so do engines reading lists the website saves with `native`.
- A stored `ollama` allows own servers (`local-server`) only. Turning on
  "Open-weight (Ollama)" on the website today therefore starts working for
  Ollama, LM Studio and the rest, and still does not allow brindle's runtime.
- Hosted API-key models behave exactly as today: with `native` listed they
  run, subject to `allowed_models`, personal-key denial and managed routing as
  now. They also run with `hosted-api` listed.
- **An older engine given only the new slugs refuses every native model,
  local and hosted.** It knows only `native`, so `["claude", "brindle-local"]`
  reads as "no native": deny by default. The website must not expect an old
  engine to honour `brindle-local`, `local-server` or `hosted-api`; members
  update brindle to get them. `test_only_new_slugs_refuse_native_on_a_provider_only_check`
  pins this for the new engine too: any path that still asks the provider-only
  `refusal("native")` keeps refusing.
- Website migration, on edit only (a stored list is never rewritten unasked):
  when an admin flips any provider switch on a list with a legacy alias, the
  website first expands both aliases (`native` → `brindle-local`,
  `local-server`, `hosted-api`; `ollama` → `local-server`), then applies the
  switch, and stores neither alias again. Expanding `ollama` matters as much
  as `native`: a kept `ollama` would still grant own servers after the admin
  turned them off. The result decides the switched kind as the switch says
  and every other kind as before; `website_edits` in the contract has the
  website migration examples.

### Model ids admins allow

`local_model_allowed(allowed_models, kind, model, file_id)` checks the allowlist. With
`allowed_models` None, any model. Otherwise:

- brindle local, catalog: by catalog name (`qwen3.8-27b`, `qwen3.5-4b`,
  `qwen4-35b`), exactly, as `model_allowed` matches today.
- brindle local, the person's own GGUF (`model == "custom-gguf"`): allowed by
  `custom-gguf` (any file of the person's own) or by its file id,
  `gguf-<sha256 of the file>` (69 characters, fits the website's model-id
  pattern, no `:` so the website doesn't infer `ollama`). An id not yet known
  is unknown and never matches a `gguf-` grant (deny by default).
  `selection()`'s `brindle-<hash>` alias is not used: it includes the file's
  path and stat, so it changes with every copy. How the id comes to be known
  is below.
- own server: by the name the server reports (`qwen3-coder:30b` from Ollama,
  `qwen/qwen3-coder-30b` from LM Studio), exactly. No tag defaulting
  (`:latest`) and no normalisation across servers. No model → refused.
- A `gguf-` id is only ever an own-file grant: a server reporting a model by
  that name is not allowed by it.
- Names are not scoped by kind: listing `qwen3.8-27b` and `local-server`
  allows a server that serves a model of that name. The kind switch is the
  gate; a name is the server's claim.
- hosted API: `model_allowed` exactly as today.

### Identifying the person's own GGUF

Today a custom GGUF is explicitly unverified: brindle has no digest for it,
and `runtime._matches` only records a match against a digest it already
knows (the pinned catalog files). Setup and download (`local_setup` lines
491-547) authorize before doing anything, so an id can't come from setup:
under a `gguf-`-only grant, setup would be refused before it could learn it.
So identifying is a step of its own:

- `runtime.register_model_file(path, progress)` hashes the file and
  writes `{path, fingerprint, sha256}` (the `_fingerprint`: device, inode,
  mode, size, mtime, ctime) to a private record under the runtime folder. It
  follows `_matches`: open with `private_file.open_no_link`, take the
  fingerprint from `fstat` before hashing, and record only if `lstat` gives
  the same fingerprint afterwards (a file changed while hashed gets no id);
  the record is read and written with `_read_record` / `_write_record`, so
  through a temp file in its folder, and is POSIX-only like them (the runtime
  runs only on Apple Silicon macOS). It reads the file only, so it
  needs no grant: identifying a file allows nothing. Settings starts it as a
  cancellable background job, like a download, when the person chooses a
  GGUF (`local_runtime_model_path`), and shows the id for the person to give
  their admin.
- `runtime.model_file_id(path)` returns `gguf-<sha256>` only while the
  record's path and fingerprint match the file now; any change (replaced in
  place, touched, moved) gives None until it is identified again.
- Binding to the launch: `runtime.Selection` gains `file_id`, filled by
  `selection()` from `model_file_id`. The existing `expected` comparisons
  (`start_llama`, `local_setup`'s `recheck`, `_launch_policy` in
  `launch_guard`) then refuse a launch whose file changed after the policy
  check, and `_launch_policy` passes `choice.file_id` to `allows_native`.
- Tests: `test_registered_gguf_is_named_by_its_digest_until_the_file_changes`
  (an unidentified file has no id, the registered one has its digest, a
  rewrite invalidates it); the contract's "one own GGUF by its id" rows cover
  the decision for a known id, another id and no id.

### The available_models report

`reportable_models` gathers the inputs for two entries built by
`model_availability.local_report`:

```json
{
  "ollama":        ["qwen3-coder:30b"],
  "brindle-local": ["qwen3.5-4b", "qwen3.8-27b", "gguf-e3b0...b855"],
  "local-server":  ["qwen/qwen3-coder-30b", "qwen3-coder:30b"]
}
```

- `brindle-local`: catalog models whose files are verified (`runtime.model_path`
  not None), sorted, then the own GGUF's `model_file_id` if it has been identified.
  Reported only where `runtime.supported()`.
- `local-server`: the union of model ids from Ollama on 11434 and every saved
  server (`local_models.saved_servers`), sorted, through the same id filter
  and 64-id cap as today. Never a URL, host or key.
- Reports that fit still include `ollama`, for websites that don't know
  `local-server`.
- Inconclusive is None, as today: a server that couldn't be listed leaves the
  previous report alone unless something else was found.

The engine caps the URL-encoded entitlement query at 2,000 bytes, including
`org_id` and `providers`. If a report exceeds the budget, the engine first drops
`ollama` when `local-server` already contains all its ids. If the report still
exceeds the budget, each provider gets one turn per round to add a whole id,
with `brindle-local` and `local-server` going before CLI catalogs. The engine
omits the report if no id fits. A trimmed report may leave models off the
website's list. An admin can still type a model id.

If a gateway refuses a request carrying the report with HTTP 413, 414, or a 403
without an API JSON error, the engine sends the same entitlement request once
without the report.

The website must: add `brindle-local` and `local-server` to
`MODEL_REPORT_PROVIDERS`; show `ollama` and `local-server` reports as one
"own servers" group; file `brindle-local` models (and `gguf-` ids) under the
brindle runtime switch, not `other`; and keep accepting `ollama` from older
engines.

## Engine paths that must apply the guard

Each must ask `Access.allows_native` with the profile, the kind and (for
`custom-gguf`) the file id, and stop asking `refusal("native")`,
`allows_run("native", ...)`, `model_allowed(...)` on the raw name or
`allows_profile(..., "native", ...)` alone. Any of those left in place breaks
the new switches: a provider-only check refuses a worker admitted on a
`local-server`-only list, and a raw model-name check refuses `custom-gguf`
admitted by a `gguf-` grant.

The kind is always classified from the **effective endpoint**: the profile as
it will launch (`agents._profile_for`, then `runner.endpoint_for(profile)`),
not the profile's name or a recorded pick. That includes launching onto a
llama-server that is already running: `start_llama` returns early when the
server is present, without running `launch_guard`, so the runner's admission
check below is the one that covers reuse.

| Path | Where | Kind |
|---|---|---|
| assign / handoff admission | `ProPolicy.check_assign` (`AssignInfo.kind` and `file_id`, from `policy._profile_fields`, which also returns the profile's `api` and `base_url`) | from the profile |
| native runner admission | `runner._run_native` → `agents._check_launch_model` (`agents.py:2876`): for provider `native`, its model and provider checks become `allows_native` on `endpoint_for(profile)` | from the effective endpoint; covers a reused server |
| routing policy | `service.routing.RoutingPolicy.policy_refusal` (and `refusal`, which calls it): its `acc.refusal(provider)` and `acc.allows_run` checks become `allows_native` when provider is `native`, kind from the profile's frozen fields (a native supervisor's recorded route is judged on those, as today) | from the profile |
| profile check shared by pickers | `Access.allows_profile` → `allows_native` when provider is `native` | from the profile |
| runtime setup and download | `local_models._allowed` (`start_setup`, `start_download`, `turn_on_routing` via `_offered`) and `local_setup`'s `recheck` | `brindle-local`, with `Selection.file_id` for `custom-gguf` |
| launch admission | `serve._launch_policy` (in `start_llama`'s `launch_guard`), with `choice.file_id` | `brindle-local` |
| own server save | `local_models.save_model` | from the saved base_url (`local-server`, or `brindle-local` if it is a reserved port) |
| worker picker and Settings lists | `worker_models.allowed` / `offered` (RUNTIME, LOCAL, KEY picks), `runtime_status`, `runtime_models`, `saved_models` | from each pick's profile |
| routing availability | `worker_models.ready` and the size routing that falls back (`local_fallback`): a refused kind is never a fallback target | from the profile |
| supervisor picker | `Access.clis` / picker's native entry: offered if any kind is allowed | any |

Refusal text names the switch: "org X doesn't allow brindle's local runtime" /
"members' own model servers", never "native".

## Alternatives

- Keep one `native` switch, map website `ollama` → `native`. Rejected: no
  separate switches, and it would allow hosted keys with the Ollama switch.
- Two slugs only (`brindle-local`, `local-server`), hosted stays on `native`.
  Rejected: with `native` meaning all three, an admin could never allow hosted
  keys while blocking a local kind.
- Scope model ids by kind (`brindle-local/qwen3.8-27b`). Rejected for now: the
  website stores plain ids and reports carry plain ids; the kind switch is
  enough gate.
- Classify unknown https hosts as hosted. Rejected: brindle can't tell a
  company gateway from a member's rented GPU box; unknown is the member's own.

## Risks

- Old engines refuse native entirely under new-slug lists (above). Mitigation:
  the website can show members on an old version from the entitlement refresh.
- Drift in the hosted host list: a new hosted pick whose host isn't listed would be
  classified `local-server`. Mitigation: derive the list from `worker_models`
  KEY picks, and a test that every KEY pick classifies `hosted-api`.
- An own GGUF replaced or touched in place loses its id (its fingerprint no
  longer matches the record) until the person identifies it again, so a
  `gguf-`-only grant refuses it meanwhile. Settings says so and offers to
  identify it; setup itself never identifies.
- Managed routing gives every native profile its endpoint, so under it all
  native workers are `hosted-api`, brindle's runtime included. That matches
  today, where managed routing already replaces a native profile's base_url.

## Rollout

The engine implements the policy and model reports described above. The
separate website rollout accepts the report keys, adds the two switches, and
migrates legacy aliases on edit. Lists with the new slugs require a brindle
version that supports them.

## Open questions

None.
