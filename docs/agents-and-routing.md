# Agents and routing

When brindle gives out a task, it decides which agent does it. This page
explains how that choice is made, how to make your own agents, how rules shape
what an agent does, and how to keep the choice in your hands.

## How a task gets its agent

The supervisor sizes each task as a **kind of work**:

| Kind | Meant for | Default agent |
|---|---|---|
| `light` | small, well-specified, mechanical work (docs, renames, simple tests) | `dev.claude-haiku` (Claude Haiku, low effort) |
| `medium` | a normal feature or bugfix in one area | `developer` (Claude Code default model) |
| `heavy` | architecture, broad refactors, subtle bugs | `dev.claude-opus` (Claude Opus, high effort) |
| `advanced` | complex, long-running system design and implementation | `dev.claude-fable` (Claude Fable, high effort) |
| reviewer | checking a worker's branch before it merges | `review.claude-sonnet.high` (the `reviewer` config key) |
| supervisor | planning, handing out tasks, merging | your Claude Code model, or the CLI you pick with `brindle -s` |

Light, Medium, Heavy and Advanced are brindle's task-size words. Worker names
come from the model, with effort shown in parentheses when set; for example,
**Claude Opus (high)** · runs in Claude Code.

Naming an agent always wins: a task given an `agent_profile`, or a milestone
with a `profile`, skips routing entirely.

### The fallback order

For each of `light`, `medium`, `heavy` and `advanced`, the `routing` setting
lists agents in the order brindle tries them. These are the defaults:

```json
{
  "routing": {
    "light":    ["dev.claude-haiku", "developer", "dev.gpt", "dev.qwen3-coder"],
    "medium":   ["developer", "dev.gpt", "dev.claude-opus"],
    "heavy":    ["dev.claude-opus", "dev.gemini", "developer", "dev.gpt"],
    "advanced": ["dev.claude-fable", "dev.claude-opus", "dev.gemini"]
  }
}
```

Routing skips agents whose CLI or local model server is unavailable. It also
skips providers during a rate-limit cooldown or a subscription limit. At 97%
usage with more than 20 minutes until the window resets, routing holds new work
and running workers are asked to save their progress. A model cap applies to
that model only.

Provider health governs quota routing, including in repositories with legacy
`usage_limit` or `limit_headroom` settings. `limit_cooldown_minutes` sets how
long a provider that hit its limit counts as unavailable. The reply to the
supervisor says what was picked and why, or which candidates are waiting and
when their limits lift.

A `native` profile that runs a local model can also name a backup with
`fallback:` in its profile (for example `dev.qwen3-coder` falls back to
`dev.claude-haiku` when its local model isn't available). `fallback:` only
applies to local models; for any other provider, put the backups in the
ordered `routing` list instead.

To change the order, set a tier in `.brindle/config.json` (shared with your
team), `.brindle/config.local.json` (just you, this repo) or
`~/.brindle/config.json` (every repo). A tier you set replaces that tier's list;
tiers you leave out keep theirs:

```json
{"routing": {"light": ["dev.gpt", "developer"]}}
```

`brindle doctor` shows the list in effect for each tier and the file it came
from.

brindle reserves Fable for design-heavy work (`fable_for_design_only`, on by
default; set `"fable_for_design_only": false` in one of those config files to
let any task in a tier that lists Fable use it). The supervisor marks tasks where Fable best fits shared designs,
interfaces or tricky architecture with `assign(design_heavy=true, ...)`.
This flag is independent of task size: it makes `dev.claude-fable` eligible
within the task's routing tier without changing its weight. For example,
`assign(weight="advanced", design_heavy=true, task="Design the shared interfaces")`
can use Fable; an unmarked advanced task skips it and tries `dev.claude-opus`
next in the default list when there is no standing choice for Fable.

Type “Use Fable” in Brindle app chat to authorize Fable for that session,
under the current company identity. It can be one clause of a sentence (“fix
the login bug, use Fable”). To keep it for the repo's later sessions too, ask
outright: “Always use Fable”, “Use Fable from now on” or “Use Fable in every
session”, which also covers repos already attached to the session. Anything
that limits it (“for this task”, “just this once”) keeps it to the session.
In a signed-out local setup, choices apply only while signed out. The
supervisor can see standing choices in `list_agent_profiles` and select the
model directly.
A directive with a condition (“use Fable if the tests fail”) or one about
the model (“Review this patch with Fable”) grants nothing. A sentence that
names a model and has a negation or withdrawal word withdraws it, even as a
question (“why didn't you use Fable?”), apart from a double negation (“don't
stop using Fable”).
Weight routing and hosted learning can also consider Fable for heavy and
advanced jobs under the repo's routing and policy rules. Type “Stop using
Fable” to withdraw the choice for this session and the repo, or “Use the
defaults” to clear them all. Queued assignments retain the profile selected
at assignment.

## Profiles (custom agents)

A **profile** is a markdown file that defines an agent: a model (and effort),
the instructions it gets, and the rules it follows. brindle looks for profiles
in `.brindle/agents/` (this repo), then `~/.brindle/agents/` (you), then your
org's library, then its built-ins.

Older configs may still name built-in profiles with their former IDs, such as
`developer-heavy` or `developer-codex`; brindle maps these to the current IDs
when it reads them. Update saved configs to the new IDs when convenient.

```markdown
---
name: frontend
description: React/TypeScript specialist
extends: developer
model: sonnet
effort: medium
rules: style/minimal-diff
---
You are a frontend engineer. Prefer the project's existing components...
```

`extends` starts from another profile and overrides only the fields you set;
your instructions are added after the parent's. `provider` can be `claude`,
`codex`, `antigravity`, `opencode`, `native` (local models) and others; see the
README's "Agent profiles" section for every field.

### Make one from the command line

```sh
brindle profile new frontend --extends developer --rules style/minimal-diff \
  --description "React/TypeScript specialist"
```

This writes `.brindle/agents/frontend.md` (add `--user` to write to
`~/.brindle/agents/` instead). Edit the file to set the model, effort and
instructions. Then:

```sh
brindle profile show frontend   # the profile as brindle resolves it
brindle profile lint            # check every profile: parents, packs, patterns
```

### Make one in the desktop app

Open the **Agents** tab and choose **Make a custom agent**. Pick the model and
effort, write its instructions, add rules, and choose **Use it for**:

- **Any kind of work**: the agent is one more choice brindle may route to.
- **A specific kind** (light, medium, heavy, advanced or reviewer): the agent
  takes that kind of work, ahead of the built-in one.

In config terms, choosing a kind puts your agent first in that kind's `routing`
list (or sets `reviewer`); "any kind" adds it as a candidate. You can do the
same by hand:

```json
{"routing": {"medium": ["frontend", "developer", "dev.gpt"]}}
```

```json
{"reviewer": "backend-auditor"}
```

## Rules and rule packs

A **rule** is a short instruction added to an agent's brief, such as "Make the
smallest change that completes the task." Rules are grouped in **rule packs**,
and a profile turns them on with `rules:` (a comma-separated list). A pack's
text goes into the agent's prompt for every provider.

Built-in packs:

| Pack | What it asks |
|---|---|
| `security/backend` | no shell-outs from input, no `eval`, no unsafe deserializing, no secrets in code |
| `tests/only` | change tests, not the code under test; every diff must touch a test file |
| `style/minimal-diff` | the smallest diff that does the job; no drive-by cleanups |

A pack can also carry checks brindle runs on the branch before it merges, so a
broken rule sends the branch back to the worker like a failed check:

```markdown
---
name: security/backend
description: Backend code handles untrusted input, secrets and the shell carefully
deny_deps: [pickle]              # names that may not be imported or added to a manifest
require_tests_for: [src/**/*.py] # a change here must come with a test file in the diff
deny_patterns:                   # regexes no added line may match
  - shell=True
---
Treat every input that crosses a trust boundary as hostile until validated...
```

### Add your own

Save a pack as `.brindle/rules/<name>.md` (shared with the repo) or
`~/.brindle/rules/<name>.md` (yours); `team/api.md` is used as `team/api`. Then
name it in a profile's `rules:` line. In the desktop app you can add a rule
from the **Library**. A pack a profile names but that can't be found stops the
launch, so a rule never silently stops applying; `brindle profile lint`
catches this earlier.

Rules for every supervisor in a repo go in the `rules` config key:

```json
{"rules": ["Fix review findings without asking"]}
```

With brindle Pro, when reviewers keep asking for the same change,
`brindle rules suggest` offers it as a rule, `brindle rules accept ID` adds it
to `.brindle/rules/learned.md` (a pack every profile in the repo picks up) in the
checkout you run it in (the main checkout when git ignores the file there). A
rule written to a worktree applies once its branch is merged. And
`brindle rules reject ID` dismisses it for good.

## Hosted learning can change the choice

With a plan that includes hosted learning (brindle Pro and Team), brindle can
choose among the candidates in a kind's `routing` list instead of always taking
the first. That means **the profile used for a kind of work can differ from the
default**; the reply to the supervisor says `learning picked it` when it did.

When the hosted learner advertises support for model signals, brindle can send
the provider and public model ID for the agent that ran and for each routing
candidate with a configured model. Model IDs that brindle cannot map to a
public catalog ID in the learner's accepted format are reported as `other`.
Task text, paths and branch names stay on your machine.

Your choices are never overridden. To keep a choice fixed:

- **Name the agent.** A task's `agent_profile` or a milestone's `profile`
  always wins over learning.
- **List one agent for the kind.** Learning only chooses between two or more
  candidates, so `{"routing": {"heavy": ["dev.claude-opus"]}}` pins that kind.
- **Pin the reviewer.** Learning can also change which agent reviews a
  branch, and neither of the above locks that. The `reviewer` key sets the
  baseline reviewer, which learning may still replace; to fix it, set
  `review_profile`, which keeps learning enabled for everything else:
  `{"review_profile": "reviewer"}` (or another reviewer profile).
- **Turn learning off** with `"learning": "off"` in `.brindle/config.json` or
  `~/.brindle/config.json`.

## Review a whole pull request

Type `/pr-review` in supervisor chat to ask for findings without changing
or publishing anything. For a companion repository attached to the session,
include its alias in the request. The supervisor uses `review_pr(repo="alias")`
to review the committed HEAD in the session's worktree for that repository,
including commits you have yet to push. Wait for the verdict after Brindle
acknowledges the request.

From a terminal outside the agent sandbox, use
`brindle review pr` for the current branch, `brindle review pr --base origin/main`
to choose the target, or `brindle review pr 123` to inspect a published PR.
Commit local edits first so the review includes them.

The default base is the last fetched remote default branch when available.
Fetch before reviewing if that reference may be stale. A numbered review
uses GitHub's published commits and leaves your current branch in place.
It instructs the reviewer to inspect the PR statically and skip running its
code. For runtime verification, use a trusted local checkout and follow
your sandbox permissions.
For unpublished work on an existing PR, use the local command with
`--base` pointing at the PR's target.

Brindle uses the repository's configured reviewer and gives it the shared
whole-PR instructions and a temporary checkout. The command
returns 0 for approval, 1 for findings and 2 if the review could not finish.

Brindle reports the location of any probe files it retains. Once the review
has ended, you can remove retained probes when you no longer need them.

The supervisor also runs this review before opening a PR or pushing an
update. One reviewer traces the integrated change through its callers,
checks repository rules, and looks for conflicting settings, changes in
ownership, concurrent edits and interrupted operations. An approval applies
only to the reviewed base and head. The supervisor checks blocking findings
and requests another review after fixes.

This is a supervisor instruction. Running Git or GitHub commands directly
does not trigger it. Worker branch reviews and native Codex `/review`
remain available separately.

## Org policy (Enterprise)

An organization can limit which providers and models people may use. Its
policy's `allowed_providers`, `allowed_models` and `allowed_profiles` decide
what the picker (`brindle -s`), the workers screen and the desktop app's model
lists show; anything else doesn't appear, naming it is refused with the reason,
and saved picks are re-checked at every launch. Enterprise orgs can also pin the
route workers run on and disallow personal API keys. See `brindle account org
policy` for the policy that applies to you, and "Managed models" in the README
for the details.

## Brindle's local runtime on Mac

On Apple Silicon, open `brindle -s`, press `w`, and choose the model under
**local (brindle llama.cpp)** for light or medium tasks. The picker offers
**Qwen3.5 4B** for light tasks with at least 16 GiB of unified memory.
**Qwen3.8 27B** and **Qwen4 35B** support both sizes at 32 and 48 GiB,
respectively. Each size can use its own local or cloud model. Brindle downloads
and verifies the engine and model, then starts one loopback server per model.
Each launch budgets for model weights and context alongside models already
running or loading. If setup fails, the picker shows the reason and keeps
your current routing.

To opt into local reviews after setup, set `review_profile` to the profile
matching your installed model, `review.qwen3.8-27b`, `review.qwen3.5-4b`, or
`review.custom-gguf`.
The developer and reviewer profiles have hosted fallbacks.

Set `local_runtime_context_tokens` (tokens per agent) and
`local_runtime_parallel` (simultaneous agents) in repo or user config to
size the next server launch. Each slot reserves extra context for replies.
Workers cap their prompt budgets at the context available on the running
server. Higher values require more memory. To turn it
off, reset the worker pick to **built-in**, restore your previous review
profile, and remove any explicit `local_runtime` opt-in.

To use your own GGUF with Brindle's llama.cpp server, add these settings to
`~/.brindle/config.json`. Brindle reads the three customization settings
only from your user config.

```json
{
  "local_runtime_model_path": "/Users/me/models/model.gguf",
  "local_runtime_lora_path": "/Users/me/models/adapter.gguf",
  "local_runtime_extra": {
    "threads": 8,
    "batch-size": 512
  }
}
```

Each setting is optional. Use an absolute path or a path starting with `~/`
for an existing single-file GGUF. The LoRA adapter must be compatible with
the selected model. User-supplied GGUF files are unverified. Brindle still
verifies its engine and any model it downloads. The memory check counts the
model and adapter sizes and refuses to load when it cannot determine them.

The permitted extra settings are `threads`, `threads-batch`, `batch-size`,
`ubatch-size`, and `n-gpu-layers`. Use positive integers, or zero for
`n-gpu-layers` to disable GPU offload. Brindle rejects other settings and
controls the server's loopback address, port, and API key.

In the picker, choose **Custom GGUF (unverified)** to set up your model
alongside the built-in choices. If you change a file or
extra setting while the old server is running,
Brindle refuses to use the old configuration. Close or pause the sessions
using the server and let Brindle stop it before starting the new configuration.

`brindle local setup` installs and starts it without changing routing,
`brindle local status` shows what is downloaded and whether it is running, and
`brindle local remove` deletes the downloads after asking.

## Your own model server

Brindle's runtime is optional. A `native` profile works with any OpenAI- or
Anthropic-style server you run yourself, such as Ollama, LM Studio or
llama.cpp. Save this as `.brindle/agents/dev.mine.md` (or under
`~/.brindle/agents/`), then list `dev.mine` in a `routing` tier:

```markdown
---
name: dev.mine
role: developer
description: Small tasks on my own model server
provider: native
api: openai
base_url: http://localhost:1234/v1
model: my-model
context_tokens: 32k
fallback: developer-light
---
You are a developer agent. Make the requested change, test it and commit it.
```

Set the context window on your server to match `context_tokens`. Brindle
reserves ports 11535–11538 for its own runtime.
