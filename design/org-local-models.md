# Org policy for local models: brindle's runtime and members' own servers

Status: design, with engine stubs and failing (strict xfail) tests. Contract:
[`org-local-models.contract.json`](org-local-models.contract.json), run by
`tests/test_org_local_models.py::test_contract`.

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
| hosted API | `hosted-api` | `native/cloud.CLOUD_APIS` (bedrock, vertex) and hosted OpenAI/Anthropic-compatible APIs with a key (OpenRouter, ...) |

`native` stays a valid stored slug and means all three (see Compatibility).
The slugs fit the website's provider pattern (`^[a-z0-9][a-z0-9_-]{0,31}$`).

### Classifying a native profile

`team_policy.native_kind(api, base_url)` (stub) decides, in this order:

1. `api` in `cloud.CLOUD_APIS` → `hosted-api`, whatever the URL.
2. `serve.is_llama(base_url)` → `brindle-local`. This is exactly the test the
   runtime uses to claim its ports, so a URL with a query, a user name or
   another path is not brindle's runtime.
3. No `base_url` (the API's own host) or a host on the hosted list
   (`HOSTED_HOSTS`: the hosts of `worker_models` KEY picks, `openrouter.ai`,
   `api.openai.com`, `api.anthropic.com`) → `hosted-api`.
4. Anything else → `local-server`.

Rule 4 is deliberate: a URL brindle doesn't know is a server the member set
up, not a hosted API brindle vouches for. A company gateway at an unknown
https host therefore needs `local-server` (or `native`) to run. That is a
change only for policies that use the new slugs; a stored `native` keeps
allowing it.

The kind comes from the profile file (`policy._profile_fields` gains the
profile's `api` and `base_url`; `AssignInfo` gains `kind`), never from the
model name.

### The decision

`Access.allows_native(kind, model, file_id=None)` (stub) is the one test every
path asks:

```
kind_allowed(allowed_providers, kind)
and local_model_allowed(allowed_models, kind, model, file_id)
and (allowed_profiles test, as today)
```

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
- Website migration: when an admin flips one local switch on a list that has
  `native`, the website replaces `native` with the three slugs and removes the
  one switched off. It never writes `native` alongside a new slug that is
  switched off, since `native` would allow it again.

### Model ids admins allow

`local_model_allowed(allowed_models, kind, model, file_id)` (stub). With
`allowed_models` None, any model. Otherwise:

- brindle local, catalog: by catalog name (`qwen3.8-27b`, `qwen3.5-4b`,
  `qwen4-35b`), exactly, as `model_allowed` matches today.
- brindle local, the person's own GGUF (`model == "custom-gguf"`): allowed by
  `custom-gguf` (any file of the person's own) or by its file id,
  `gguf-<sha256 of the file>` (69 characters, fits the website's model-id
  pattern, no `:` so the website doesn't infer `ollama`). `runtime.model_file_id`
  (stub) reads the id only from the verified-digest record setup keeps
  (`runtime._matches`'s cache); a policy check never hashes a multi-gigabyte
  file. An id not yet known is unknown and never matches a `gguf-` grant
  (deny by default). `selection()`'s `brindle-<hash>` alias is not used: it
  includes the file's path and stat, so it changes with every copy.
- own server: by the name the server reports (`qwen3-coder:30b` from Ollama,
  `qwen/qwen3-coder-30b` from LM Studio), exactly. No tag defaulting
  (`:latest`) and no normalisation across servers. No model → refused.
- A `gguf-` id is only ever an own-file grant: a server reporting a model by
  that name is not allowed by it.
- Names are not scoped by kind: listing `qwen3.8-27b` and `local-server`
  allows a server that serves a model of that name. The kind switch is the
  gate; a name is the server's claim.
- hosted API: `model_allowed` exactly as today.

### The available_models report

`reportable_models` gains two entries, built by `model_availability.local_report`
(stub, pure) from inputs it gathers:

```json
{
  "ollama":        ["qwen3-coder:30b"],
  "brindle-local": ["qwen3.5-4b", "qwen3.8-27b", "gguf-e3b0...b855"],
  "local-server":  ["qwen/qwen3-coder-30b", "qwen3-coder:30b"]
}
```

- `brindle-local`: catalog models whose files are verified (`runtime.model_path`
  not None), sorted, then the own GGUF's file id if setup has recorded it.
  Reported only where `runtime.supported()`.
- `local-server`: the union of model ids from Ollama on 11434 and every saved
  server (`local_models.saved_servers`), sorted, through the same id filter
  and 64-id cap as today. Never a URL, host or key.
- `ollama` is still sent as now, for websites that don't know `local-server`.
- Inconclusive is None, as today: a server that couldn't be listed leaves the
  previous report alone unless something else was found.

The website must: add `brindle-local` and `local-server` to
`MODEL_REPORT_PROVIDERS`; show `ollama` and `local-server` reports as one
"own servers" group; file `brindle-local` models (and `gguf-` ids) under the
brindle runtime switch, not `other`; and keep accepting `ollama` from older
engines.

## Engine paths that must apply the guard

Each must ask `Access.allows_native` with the kind from the profile, and stop
asking `refusal("native")` / `allows_profile(..., "native", ...)` alone:

| Path | Where | Kind |
|---|---|---|
| assign / handoff admission | `ProPolicy.check_assign` (`AssignInfo.kind`, from `policy._profile_fields`) | from the profile |
| profile check shared by pickers | `Access.allows_profile` → `allows_native` when provider is `native` | from the profile |
| runtime setup and download | `local_models._allowed` (`start_setup`, `start_download`, `turn_on_routing` via `_offered`) | `brindle-local`, with `model_file_id` for `custom-gguf` |
| launch admission | `serve._launch_policy` (in `start_llama`'s `launch_guard`) | `brindle-local` |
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
- `HOSTED_HOSTS` drift: a new hosted pick whose host isn't listed would be
  classified `local-server`. Mitigation: derive the list from `worker_models`
  KEY picks, and a test that every KEY pick classifies `hosted-api`.
- An own GGUF replaced in place keeps its old id until setup re-verifies it;
  `model_file_id` must read the record only when its file fingerprint matches.

## Rollout

1. Engine: implement the stubs, wire every path above, drop the xfail marks.
2. Website: accept the report keys, add the two switches, migrate `native`
   on edit only.
3. Release note: lists with the new slugs need this brindle version.

## Open questions

None.
