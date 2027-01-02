# brindle: the full guide

Everything brindle can do, CLI and config included. New here? Start with the [README](../README.md).

A supervisor for your coding agents that won't call work done until it's proven. See the [overview](https://getbrindle.io/docs/overview/) for product details.

## Install

Moved to https://getbrindle.io/docs/overview/

## Quick start

Moved to https://getbrindle.io/docs/overview/

## Recommended use

Moved to https://getbrindle.io/docs/recommended-use/

## Driving toward a verified goal

Moved to https://getbrindle.io/docs/autopilot/

## Commands

[Commands](https://getbrindle.io/docs/commands/)

## Connect GitHub

Moved to https://getbrindle.io/docs/github/

## Token usage and history

Moved to https://getbrindle.io/docs/history/

## Shared knowledge across sessions

Moved to https://getbrindle.io/docs/shared-knowledge/

## Provider quota

Moved to https://getbrindle.io/docs/providers/

## Repo config: `.brindle/config.json`

Moved to https://getbrindle.io/docs/config/

## brindle Pro and Team

Moved to https://getbrindle.io/docs/pro-team/

## Cleanup, merging and workspace config

Moved to https://getbrindle.io/docs/autopilot/

## Agent profiles

Moved to https://getbrindle.io/docs/profiles/

## Open-weight models

Moved to https://getbrindle.io/docs/providers/

## Google Antigravity

Moved to https://getbrindle.io/docs/providers/

## Other coding tools

Brindle does not check its permission rules for Gemini CLI, GitHub Copilot, Kiro, Goose or Crush. These workers rely on each tool's own approval prompts to protect you when they run commands or edit files. The tool's own settings can affect when it asks.

Gemini CLI, GitHub Copilot, Kiro, Goose and Crush run as workers only: Brindle refuses to start them as a chat, because it can't type messages into their input box yet. Only one agent per tool can be active at a time. Choose each tool's auth and consent in the app (Settings > Workers & providers > Coding tools) or in `coding-tools.json` in your Brindle home:

- GitHub Copilot: `{"copilot": {"auth": "individual_pat", "trust_worktree": true}}`, for individual plans only, with your own fine-grained token in `COPILOT_GITHUB_TOKEN`.
- Kiro: `{"kiro": {"auth": "login", "trust_worktree": true}}`, using your own sign-in. A `KIRO_API_KEY` isn't passed through. Kiro also applies your user and workspace `permissions.yaml` files. Rules in those files can approve tool use without asking you.
- Goose: `{"goose": {"auth": "api_key", "trust_worktree": true}}` (also `cloud` or `local`), with `GOOSE_PROVIDER` set in your environment. Goose starts in approval mode, and tools saved as Always Allow in Goose's `permission.yaml` can still run without asking you.

## Gemini CLI

Install the official Gemini CLI with `npm install -g @google/gemini-cli` or through Brindle's provider installer. Brindle requires a stable release at or above 0.74.1.

In the agent profile, set `provider: gemini`. Choose your auth type and consent in the app (Settings > Workers & providers > Coding tools), or record them in `coding-tools.json` in your Brindle home (normally `~/.brindle`):

```json
{"gemini": {"auth": "api_key", "trust_worktree": true}}
```

- `api_key` uses `GEMINI_API_KEY` from the pane environment.
- `cloud` uses Vertex AI. Provide `GOOGLE_API_KEY` for express mode, or application default credentials with `GOOGLE_CLOUD_PROJECT` and `GOOGLE_CLOUD_LOCATION`.

`trust_worktree` defaults to false. Setting it to true lets Brindle trust only the individual worktree it created for the agent. The trust entry lives inside that worktree with the Brindle auth, hooks, and MCP configuration. A tracked `.gemini/settings.json` prevents Brindle from generating those local settings.

Brindle limits active Gemini agents to one per Brindle home because it cannot identify accounts behind Vertex application default credentials. Gemini can ask for approval before calling Brindle MCP tools, including `report_result`, so an unattended worker can pause for you. Restarting a Gemini agent starts a fresh conversation. Launch refuses when system auth conflicts. Brindle masks other auth choices before Gemini loads dotenv.

## Crush

Install [Crush](https://github.com/charmbracelet/crush) with `npm install -g @charmland/crush@1.2` or through Brindle's provider installer. Brindle requires a stable 1.2.x release from 1.2.1 (newer ones aren't checked yet) and doesn't bundle it ([license](https://github.com/charmbracelet/crush/blob/main/LICENSE.md)).

Set `provider: crush` in the agent profile, and choose an auth type and consent in the app or in `coding-tools.json`:

```json
{"crush": {"auth": "api_key", "trust_worktree": true}}
```

- `api_key` uses a pay-as-you-go provider key from the pane environment, such as `ANTHROPIC_API_KEY`, `OPENAI_API_KEY` or `HYPER_API_KEY`. Coding-plan keys aren't passed through.
- `cloud` uses Bedrock, Vertex AI (`VERTEXAI_PROJECT` and `VERTEXAI_LOCATION`) or Azure OpenAI credentials from the pane environment.
- `local` uses the providers in your global `crush.json`, such as Ollama or LM Studio.

A profile's `model` is written as `provider/model`. Each launch keeps its config and data in the worktree's ignored `.brindle-crush/` folder, so logins stored by `crush login` aren't used and the Copilot provider is disabled. Don't sign in inside the pane: those are subscription logins. `trust_worktree` also covers the repository's own Crush config, including its hooks.

Brindle checks the key names in the Crush config files that get merged (never the values) and refuses a launch when:

- a provider has an `oauth` or `auth` entry, or doesn't match your auth type (`api_key` on a `local` provider, or a Bedrock, Vertex or Azure entry outside `cloud`)
- `permissions.allowed_tools` or `permissions.safe_commands` is set, or a custom tool or one of its actions sets `skip_permission`
- there's a `crushrc` or a `*.sh` plugin, which Brindle can't check
- a file can't be parsed as JSON

Crush asks before tool calls, including Brindle's `report_result`, so an unattended worker can pause for you. Queued messages are typed into a worker's pane after a turn ends. Restarting a Crush agent starts a fresh conversation.

## How it works

Moved to https://getbrindle.io/docs/overview/

## Development

For development, install the project dependencies and run the focused tests for your change:

```sh
uv sync
uv run pytest
```

### CI

GitHub runs tests on pull requests and pushes to `main` on Ubuntu and macOS, using Python 3.12. Changes that only touch docs run no CI jobs.

To run the same checks locally on a clean export of the commit:

```sh
scripts/ci_local.sh
scripts/ci_local.sh --full
```

The first command runs Python 3.12 here and on Linux; `--full` also checks Python 3.11 and 3.13. The pre-push hook is off by default; `git config core.hooksPath .githooks` turns it back on.

### Releasing

brindle and its desktop app share one version number because the app bundles its engine.

1. Run `scripts/bump_version.py X.Y.Z` (`--dry-run` previews changes), then commit and push. It updates the package version and app package files; CI checks that they match.
2. Write release notes, run `scripts/release_footer.py NOTES.md`, and create a GitHub release tagged `v<version>`.
3. The Publish workflow tests, builds, and uploads to PyPI via Trusted Publishing.
4. Tag the same commit `app-v<version>` for the desktop app.

## License

brindle is source-available, not open source. You may install and use it under the [brindle License 1.0](../LICENSE), subject to its terms.

This project is unrelated to the Brindle desktop app at brindle.dev.
