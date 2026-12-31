# Adding a coding CLI

Add one public module here and one file under `tests/coding_tools/test_<tool>.py`.
Use `gemini.py` as an example. Export `SPEC = ToolSpec(...)` with a unique name,
display title, official binary and install command, terms and a `prepare(ctx, auth)`
function returning environment overrides and arguments. Keep imports of
`brindle.providers` inside functions to avoid circular imports.

At startup every public module except `provider.py` contributes a spec to
`SPECS`. Import errors, missing specs and invalid terms stop discovery.
The launch registry, installer and installed-provider UI list use this tuple.

For hooks, use `_shared.hook_command(SPEC.name, event, agent_id)` and set
`hook_main` on the spec. The handler receives the database, agent ID, full
`<name>-<event>` and raw stdin. Verify the agent belongs to the tool before
handling the event. Return a JSON object or `None`. For worktree settings,
validate the directory, then use `_shared.check_local_files`, `read_object`,
`write_trust` and `write_settings` under the checkout lock. Keep trust private
and scoped to the consented worktree.

A CLI with no way to take the first prompt on its command line sets
`ready_screen`, a pattern of its empty input box. Brindle waits for it, then
types the prompt.

## Compliance

- Launch only the vendor's official binary. Never read credential files or
  put secrets in arguments, errors or logs.
- Use the explicit authentication choice from `CodingProvider.user_setup()`
  in the user's `coding-tools.json`. Profiles and environment variables
  cannot choose a method or grant trust.
- Record `Terms` with verdict, permitted methods, attendance restrictions,
  HTTPS source URL and review date. Refuse unknown terms, auth, run mode
  or unverifiable policy. Never pass auto-approve flags.

## GitHub Copilot CLI

Use the [official CLI](https://docs.github.com/en/copilot/how-tos/copilot-cli/set-up-copilot-cli/install-copilot-cli)
1.0.129 or later in a Brindle worktree. In your user `coding-tools.json`, add
`"copilot": {"auth": "individual_pat", "trust_worktree": true}` only if you
use an individual plan. Set `COPILOT_GITHUB_TOKEN` in your environment to your
own [fine-grained token with Copilot Requests](https://docs.github.com/en/copilot/how-tos/copilot-cli/set-up-copilot-cli/authenticate-copilot-cli).
Brindle checks presence only. Your selection confirms the plan and token type.
Business, Enterprise, stored login, Entra and BYOK are unsupported.
GitHub may use individual inputs and outputs for training unless you opt out
in account settings under [GitHub's terms, section J](https://docs.github.com/en/site-policy/github-terms/github-terms-of-service).

Brindle passes MCP and a local plugin to each terminal launch. It writes the
plugin in the worktree's ignored `.brindle-copilot/` directory and the profile
instructions in Brindle's own `copilot-instructions/` directory. Answer Copilot's trust and tool-permission prompts yourself.
Even unattended workers wait for approval when Copilot prompts for a Brindle
MCP tool such as `report_result`. Brindle checks local settings before launch.
If runtime policy prevents the stop hook from running, queued mail stays
pending and Brindle gets no turn completion signal. If Copilot stops waiting
after the hook takes mail from the queue, the message can go undelivered.
