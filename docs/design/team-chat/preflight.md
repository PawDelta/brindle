# Team chat: preflight (brindle half)

Every outside dependency the brindle build and its final verification need, each proved by
using it, with the command run and what it returned. Run on 2026-12-08 and 2026-12-09 on the
developer's Mac (Darwin 25.6.0, arm64), from the worktree of branch
`team-chat/d2a-preflight-usecases`. The pawdelta-web half is in that repository's own
`docs/design/team-chat/preflight.md` (card d1).

Paths in the commands below: `$WEB` is the local pawdelta-web checkout (a sibling of the
brindle checkout); `$SCRATCH` is a session scratch folder outside both repositories. Secrets
(tokens, keys) were never printed.

## Unavailable

| Dependency | Command | Result | What happens |
|---|---|---|---|
| AWS account (AppSync Events, Streams, Pipes, EventBridge, S3) | `aws sts get-caller-identity` | `NoCredentials: Unable to locate credentials` (the CLI itself is installed: `aws --version` → `aws-cli/2.43.4`) | Recorded unavailable at the person's instruction; work continues. The brindle side needs AWS only through the server: every brindle check runs against pawdelta-web's local server and local adapters. The AWS proof is the last part of z1 and blocks only the release. |

Nothing else is unavailable.

## Proved available

| # | Dependency | Command | Result |
|---|---|---|---|
| 1 | uv (Python runner and env) | `uv --version` | `uv 0.12.19 (Homebrew 2026-09-24 aarch64-apple-darwin)` |
| 1a | brindle installs and runs from this branch | `uv run brindle --help` | Created `.venv` with CPython 3.13.15, built brindle from this worktree, printed the command list |
| 2 | Node and npm (app build) | `node --version`; `npm --version` | `v24.21.0` (the app needs `>=20.19.0`); `11.19.0` |
| 2a | The app builds | `npm --prefix app run build` (`tsc -b && vite build`) | Exit 0, `✓ built in 538ms`; only the existing chunk-size warning |
| 3 | App e2e runner, Chromium | `app/node_modules/.bin/playwright test -c app/playwright.config.ts flows.e2e.ts --project=chromium` | `7 passed (24.7s)` |
| 3a | App e2e runner, WebKit (the engine Tauri uses on macOS) | `app/node_modules/.bin/playwright test -c app/playwright.config.ts flows.e2e.ts --project=webkit` | First run: all 7 failed, `Executable doesn't exist at .../ms-playwright/webkit-2359/pw_run.sh`. Fixed with `app/node_modules/.bin/playwright install webkit` (exit 0). Re-run: `7 passed (26.3s)` |
| 4 | A real brindle daemon | `uv run brindle daemon status` | 2026-12-08: `running: pid 12323, brindle 0.6.17, socket ~/.brindle/daemon.sock`. 2026-12-09, after the machine's restart: `running: pid 880, brindle 0.6.17` |
| 4a | A real session on that daemon | brindle MCP `list_agents` | This worker, `3df47560 dev.claude-opus/claude processing mode=assign parent=f27f34ee`, on branch `team-chat/d2a-preflight-usecases`, with its supervisor `f27f34ee` and the pawdelta-web worker `ec82e5cd` listed beside it |
| 4b | brindle's own tool check | `uv run brindle doctor` | `brindle can run; 6 warning(s) worth a look`: daemon running, Claude Code, Codex and Antigravity signed in, brindle Pro plan enterprise with the `team` feature. The warnings are about the main checkout (uncommitted changes, merged worktrees, no graphify graph, agent environment in report mode) and the Ollama context length (row 8a) |
| 5 | The pawdelta-web checkout | `git -C $WEB log -1 --format="%h %ci %s"` | `269f6a4 2026-12-07 ...`, with its virtualenv at `$WEB/.venv` |
| 5a | Its `scripts/brindle_local_backend.py`, run from brindle | `$WEB/.venv/bin/python $WEB/scripts/brindle_local_backend.py --port 18765 --out $SCRATCH/seed.json` (from this worktree) | `seeded; serving http://127.0.0.1:18765`; the seed holds `base`, `kid`, `public_key_hex`, `orgs` (alpha, beta), `users` (owner, member, outsider), `ci_token`, `plans`. Stopped after the check |
| 5b | The real server code answers a seeded member | `uv run python -c "...GET {base}/orgs with the member's access token..."` | `HTTP 200 ['alpha', 'member@example.com (personal)']` |
| 6 | Two real daemons through the real server code, locally | `uv run python scripts/live_two_daemons.py --server-script $WEB/scripts/live_local.sh --work $SCRATCH/live2 --only 1` | `[PASS] 1. alice's edit reaches bob and back`. Two daemons from this checkout, each with its own `BRINDLE_HOME` and the run's key pinned in its own process, exchanged an edit through pawdelta-web's local server and live relay. This harness is the pattern for d2's thin slice and the team-chat journeys (spec.md, Use cases) |
| 7 | Pull request 610 on this branch | `git log --oneline -1 --grep "(#610)"`; `ls app/src/screens/Session/Native src/brindle/native` | `4813e51d A drawn session view for every API-key, cloud and local provider (#610)`. `Conversation.tsx`, `turns.ts`, `notes.ts`, `steps.ts`, `Prose.tsx`, `NativeSurface.tsx`, `permission.ts` and `native/supervisor.py`, `native/events.py`, `native/runner.py`, `native/tools.py`, `native/loop.py` are present. Its files are on the base branch, so the cards that wait for it (c1, s2, s3) may start, and spec.md lists its files as confirmed, not provisional |
| 8 | Sign-in for a Claude Code session (the terminal form of a session) | `claude --version`; `claude auth status` | `2.1.340 (Claude Code)`; `loggedIn: true`, `authMethod: claude.ai`, subscription `max` |
| 8a | A provider for a native session (the drawn view of PR 610, where the "Told by" card is drawn) | `uv run brindle keys list`; `ollama list`; one completion through Ollama's OpenAI-compatible API | No model API keys stored. Ollama has `qwen3-coder:30b` (profiles `dev.qwen3-coder`, `review.qwen3-coder`). After the 2026-12-09 restart the Ollama server was not running (`Connection refused`); started with `ollama serve`, a completion asking for one word returned `qwen3-coder:30b 'ready'`, then the server was stopped. Before a journey with native sessions, start it as doctor advises so long prompts are not cut: `OLLAMA_CONTEXT_LENGTH=40192 ollama serve` |
| 8b | Codex and Antigravity sign-ins | `uv run brindle doctor` | Both signed in. Not needed by any team-chat use case; Codex is on the free plan, so no team-chat card is assigned to a Codex development profile |
| 9 | GitHub, for the draft pull request and CI after the first merge | `gh auth status` | Logged in to github.com, scopes include `repo` and `workflow`. Nothing was pushed: opening the draft pull request is the supervisor's step after the first merge |

## What the end-to-end runs will use

- **The server:** pawdelta-web's real server code run locally with its in-memory store and
  local adapters, started from brindle as in rows 5a and 6. A daemon trusts only pinned keys, so
  each test daemon pins the run's key in its own process, as `scripts/live_two_daemons.py`
  already does. A real install is never used.
- **The daemons:** two or more from this checkout, each with its own `BRINDLE_HOME`.
- **Sessions:** native sessions on the local Ollama model (8a) for the drawn view, and Claude
  Code sessions (8) for the terminal form.
- **The app:** built as in row 2a. The existing Playwright suite runs the app over a fake
  daemon (`shots/preview.html`), so it covers screens, not the cross-machine path. The journeys
  in spec.md drive real daemons the way `scripts/live_two_daemons.py` does, and check screens
  with Playwright where a journey needs the app.
- **Fakes**, only for the clock and outside systems: Slack and an outside agent. Never for the
  other repository.
