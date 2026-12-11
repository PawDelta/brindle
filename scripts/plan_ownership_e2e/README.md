# Plan ownership: end-to-end harness

A harness you run by hand, never in CI or pytest. It starts a real local
Library server (pawdelta-web) on a real local database, five real brindle
installations side by side, and real Claude workers. Then it drives the plan
flow through the same daemon routes the app calls. It checks the plan-ownership
work in `docs/design/plan-ownership.md` ("Complete and verified", and
safeguards 5-7).

| file | what it is |
|---|---|
| `run.py` | runs the use cases and writes the report |
| `cases.py` | the use cases |
| `driver.py` | each person's view: board column (a port of the app's `stageOf`), Inbox, local plans, org audit log |
| `harness.py` | the processes of one run, and its clean-up |
| `web_server.py` | the local Library, run inside pawdelta-web's environment; seeds the accounts |
| `setup_dynamodb_local.py` | fetches AWS's DynamoDB Local into the cache |
| `cleanup.py` | removes what a killed run left behind |
| `check_no_stubs.py`, `stubs.txt` | fails on leftover stubs in both repos; set `PAWDELTA_WEB` to the pawdelta-web checkout to scan |

## Prerequisites

- **uv** on PATH. Run everything with `uv run python ...` from the brindle
  checkout, which gives the harness brindle's own environment.
- **Java**, installed system-wide (for example Eclipse Temurin). The harness
  looks for it with `/usr/libexec/java_home`, then `java` on PATH;
  `PLAN_E2E_JAVA` overrides both. It has been checked on Temurin 27.0.1.1.
- **DynamoDB Local**: run `uv run python scripts/plan_ownership_e2e/setup_dynamodb_local.py`
  once. It downloads `dynamodb_local_latest.tar.gz` from AWS's download host into
  `~/.cache/plan-ownership-e2e/` (`PLAN_E2E_CACHE` overrides the folder) and
  checks it against the SHA-256 AWS publishes beside it. Nothing is installed
  and nothing is committed.
- **A pawdelta-web checkout**, beside brindle's main checkout or one folder
  above it (or set `PLAN_E2E_WEB`, or pass `--web`). The server runs in a
  throwaway uv environment built from its `requirements.txt` with Python 3.13.
  That environment leaves out `python3-saml`, which needs the xmlsec C
  libraries and is imported only for SAML SSO. The repo's own `.venv` is not
  used.
- **`PLAN_E2E_EMAIL`**: the base address for the test people. Each person
  gets a plus-address, `local+pe2e-<person>@host`. No address is written into
  the repo. The report, which may be committed, shows every address built from
  it as `<PLAN_E2E_EMAIL>+pe2e-<person>` and your home folder as `~`. The run
  dir (outside the repo, removed at the end) holds the real addresses. When
  it is unset, which is the default to keep, the run uses `pe2e@example.com`
  (RFC 2606's reserved domain): accounts, invites and email work the same, and
  every message is delivered to the run's own Mailpit, never to an inbox.
- **A signed-in Claude Code** in brindle's Claude config home
  (`~/Library/Application Support/brindle/config/claude`, or set
  `PLAN_E2E_CLAUDE_CONFIG_HOME` to another signed-in one). The supervisor and
  the workers run as Claude. Codex isn't used: the test repo's config names
  `dev.claude-haiku` workers and a `review.claude-sonnet.low` reviewer.
- **A global git identity** (`git config --global user.name/user.email`).
  brindle's session preflight needs one, and the test repo's commits use it.
- **Mailpit** (`brew install mailpit`), or Docker to run `axllent/mailpit`:
  each run's local mail server (see "Email").
- **Optional, for real email**: `BRINDLE_SMTP_PASSWORD` (and
  `BRINDLE_SMTP_USER` / `BRINDLE_SMTP_LOGIN` if they differ from the server's
  defaults), with `run.py --real-smtp`. This is the Google Workspace app
  password the deployed Library reads from SSM. Without the flag they are not
  passed to the local server: Mailpit is used.

## Running

```
export PLAN_E2E_EMAIL=you@example.com
uv run python scripts/plan_ownership_e2e/run.py --list
uv run python scripts/plan_ownership_e2e/run.py --only baseline-build --report ~/pe2e-report.md
uv run python scripts/plan_ownership_e2e/run.py --all --report ~/pe2e-report.md
```

- `--list` prints every case with its steps and its cost: `cheap` cases use
  only the daemon routes and the Library (a plan is proposed by a session
  whose supervisor runs no process), `workers` cases start real supervisors
  and workers. The `uc01`..`uc41` cases are the 41 use cases of
  `docs/design/plan-ownership/spec.md` section 6. Each checks what every
  participant sees: board column, owner and builder, the card's actions,
  the Inbox (the server's feed and the app's), the email the run's Mailpit
  received, the org audit log and the machine's local copy. Whatever a step
  changes outside its plan (a daemon stopped, a checkout moved aside, a
  membership deactivated, a fault armed) is put back when the case ends,
  passed or failed.
  Interruptions (uc21, uc35) are driven from outside brindle only: every
  caller reaches the local Library through a pass-through proxy in the
  harness (`harness.FaultProxy`) on the Library's public (issuer) port, and
  for one installation's requests (told apart by its sign-in's token family)
  it can lose an answer on the way back or refuse a request; daemons are
  stopped and started. No product code has
  a fault hook. A step that runs inside one daemon request with nothing on the
  wire between (an import failing right after its claim, a Build stopped
  between its supervisor row and its brief, a release stopped while it stops
  workers) is listed in the case as not reachable end to end, with the unit
  tests that stop brindle at exactly that step; the case checks they exist.
  uc37 starts a second Library with plan ownership off (`web_server.py
  --ownership off`) and an installation running brindle from before plan
  ownership (`cases.PRE_OWNERSHIP`, a pinned commit)
  (unpacked from git into the run dir). uc38 runs pawdelta-web's own
  `scripts/check_plan_ownership.py` over the run's database
  (`web_server.py --check-consistency`).
- `--store dynamodb-local` (default) runs on the real database engine. With
  `--store memory`, the server runs on pawdelta-web's file-snapshot
  `MemoryStore`, and the report marks the run **NOT VALID for the final
  verification**. A case that passes there is reported as
  `FAIL (passed on the memory store: not valid)`.
- `--keep` keeps the run dir for inspection. Processes are stopped either way.
  Afterwards, `cleanup.py <run dir>` removes the kept dir.
- `--run-dir PARENT` puts the run dir somewhere other than
  `~/.cache/plan-ownership-e2e/runs/`.

The report has one row per use case: id, title, result, what was observed, and
the brindle and pawdelta-web commits. Only **PASS** is a pass; every other
result starts with FAIL, so a grep of the report for `| FAIL` catches all of
them:

- **PASS**: the case passed on the real database.
- **FAIL**: the case failed.
- **FAIL (blocked)**: something the case needs is missing, and the row says
  what.
- **FAIL (expected today)**: the gap that plan ownership closes, as the case
  expects until that work lands (`common.Gap`). Any other failure of that case,
  such as an HTTP error on the way, is a plain FAIL.
- **FAIL (passed on the memory store: not valid)**: see `--store`.
- **PASS (remove the expected-fail mark)**: the expected gap is closed.

The report also lists every email the server tried to send and where it went
(the run's Mailpit, or with `--real-smtp` the Gmail search that finds it). It
ends with the clean-up check. `run.py` exits 0 only
if every case is PASS or FAIL (expected today) and nothing was left behind.

The throwaway test repo's `.brindle/config.json` (`harness.TEST_FILES`)
names Claude workers and reviewers only, one trivial check (`git diff
--check HEAD`) and `auto_merge_default_branch: true`. The session builds on
`main`, the repo's default branch. Without that flag the pipeline approves
each branch and then hands the merge to the supervisor, and the build never
ships.

### Use cases

| id | checks |
|---|---|
| `plus-address` | account creation and team invites take a `+` address, unchanged |
| `side-by-side` | the five installations share no state, and each is signed in as its own account |
| `baseline-build` | the author's supervisor proposes a plan with two trivial tasks. The author shares it to the org with a teammate as required reviewer and asks for approval. The teammate signs off from their own Inbox and board. The author builds it. Real workers edit, the pipeline reviews and merges both tasks, and the author's board goes Building, then Shipped. |
| `uc23-teammate-shipped` | expected to fail today: the teammate's board follows the build to Shipped. Without plan ownership, the server has no build progress, so their board stays at Approved. |

## What it costs

- **Time**: `plus-address` and `side-by-side` take about 15 s, start-up
  included. `baseline-build` took about 30 minutes on 2026-12-07 (29.6 min
  for the whole run). Rough split, all of it waiting on Claude and the
  pipeline:
  - about 3 minutes for the supervisor to propose the plan and queue its two
    assigns
  - about 1 minute for share, sign-off and build
  - about 8 minutes for each Haiku worker's one-line edit, the two running
    in parallel
  - about 5 minutes after each report before the pipeline's reviewer starts
  - a few minutes for each Sonnet review and merge
  
  `--all` adds a few seconds on top, since `uc23-teammate-shipped` reads the
  state that `baseline-build` leaves.
- **Tokens**: these come from your Claude subscription, through the shared
  Claude config home. One supervisor session (your default supervisor model)
  writes the plan and two assigns. Each worker is a small Haiku session. Each
  branch gets a Sonnet review at low effort. A baseline run is in the low
  hundreds of thousands of tokens, mostly cached prompt context.
- **No cloud resources**: no AWS account, Cognito pool or deployed Library is
  used.

## Clean-up

Every run lives in its own run dir and is removed at the end. That covers
DynamoDB Local's data, the server's seed and mail log, each installation's
`BRINDLE_HOME` and checkout, the bare origin and the logs. Before removing the
run dir, the harness:

- stops each daemon by its process group;
- kills each installation's private tmux server (`tmux -L pe2e-<run>-<person>`);
- stops the server, DynamoDB Local and Mailpit (and removes its container, if
  it ran in docker);
- removes Claude Code's transcripts for the run's folders
  (`<claude home>/projects/<escaped run path>*`);
- removes their entries in `<claude home>/.claude.json`, through brindle's own
  locked writer, with a lock file inside the run dir.

It then checks that none of it is left: no run dir, no process naming it, no
tmux session, no transcripts and no `.claude.json` entries. The report lists
anything it finds. The harness also cleans up on Ctrl-C or SIGTERM. If a run is
killed outright (`kill -9`, a crash), run `uv run python
scripts/plan_ownership_e2e/cleanup.py` to sweep every run dir under the cache,
or give it one run dir. With no arguments it skips a run whose `run.py` is
still running (the run dir's `owner.pid`); naming a run dir sweeps it anyway.

## Answers to the set-up questions

### Can two brindle daemons run side by side without sharing state?

Yes. Each installation needs these overrides; `harness.Installation.env`
sets all of them:

| shared by default | override |
|---|---|
| `~/.brindle` (database, Pro credentials, entitlement keys, audit, locks, `daemon.json`) | `BRINDLE_HOME=<run>/people/<name>/home` |
| the daemon's Unix socket and port | the socket is `$BRINDLE_HOME/daemon.sock`, so each installation has its own. `--tcp` adds a random port and token in `$BRINDLE_HOME/daemon.json`, which the driver uses as the app does. Keep the socket: on macOS and Linux every Python client (hooks, the MCP server, the CLI) reaches the daemon only through it (`daemon/holds.daemon_connection`). With `--no-socket`, as `scripts/live_two_daemons.py` runs, each MCP call and hook waits out its timeout first, minutes per call. The socket path must fit 103 bytes, which is why run dirs are named `run-<tag>`. |
| the default tmux server, which holds the person's own sessions and is the one brindle's reaper and cull look at | `BRINDLE_TMUX_SOCKET=pe2e-<run>-<name>`: a private `tmux -L` server per installation |
| the macOS Keychain for Pro credentials and keys (one service name, `brindle-pro` / `brindle-keys`, per machine) | `BRINDLE_PRO_CREDENTIAL_STORE=file`: files in `BRINDLE_HOME` |
| brindle's cache folder | `BRINDLE_CACHE_DIR=<run>/people/<name>/cache` |
| the deployed Library | `BRINDLE_PRO_BASE_URL=<local server>` |
| the pinned entitlement keys | each daemon pins the local server's key in its own process memory (`PINNED_DAEMON`), as `scripts/live_two_daemons.py` does |
| the installed brindle on PATH (`/Applications/brindle.app/.../engine/bin/brindle`, `~/.local/bin/brindle`) | `PATH` without those folders (`harness.checkout_path`). A daemon running from a worktree's venv otherwise writes the installed brindle into its agents' hooks and MCP server (`providers.engine_invocation`), and the test would exercise the installed app instead of this checkout. `baseline-build` checks that every agent CLI names the checkout's interpreter. |

Inherited `BRINDLE_*`, `TMUX*`, `CLAUDE*`, `CODEX_*`, `AWS_*`, `UV_*`,
`VIRTUAL_ENV` and `PYTHONPATH` variables are dropped first, so nothing from the
shell running the harness leaks in. brindle's process sweeps already tell
installations apart by `BRINDLE_HOME`.

One thing stays shared on purpose: **Claude Code's config home**. A worker
needs a signed-in Claude, and Claude Code ties its Keychain sign-in to the
config folder, so a fresh folder per installation would not be signed in. The
harness points every installation at brindle's Claude config home
(`BRINDLE_CLAUDE_CONFIG_HOME`). The side effects are Claude Code's transcripts
and its `.claude.json` entries for the run's folders, and clean-up removes
both. The person's `~/.brindle`, its database, their daemon and their tmux
sessions are never read or written. git's global identity is also shared,
read-only.

### Does the harness run on the real database?

Yes: on **DynamoDB Local**, AWS's local build of the real engine, with the real
`DynamoStore`. pawdelta-web's `DynamoStore` takes a boto3 resource, so the
server gets one pointed at DynamoDB Local's endpoint. The tables, keys,
secondary indexes and TTL attributes are created from the same `TABLES` lines
in `infra/setup.sh` that create the deployed ones. The only thing the harness
installs is the DynamoDB Local jar, into the cache. It uses the system Java.
`--store memory` remains as a fallback, on pawdelta-web's `MemoryStore` with
file snapshots (as `scripts/live_local.sh` does). That fallback needs no Java,
but it does not exercise the real store, and its reports say so.

What is not real: Cognito, KMS and S3. Accounts are created as the Library
creates them after a sign-in (`service.ensure_user`), and tokens and
entitlements are issued by the server's own signer with a key made for the run.
Data keys are local and blobs go in a folder in the run dir. pawdelta-web's
`scripts/live_local.sh` makes the same substitutions. The org, the invites and
their acceptance go through the real HTTP routes.

### Does account creation accept a "+" address?

Yes, all the way through. The `plus-address` case checks it on every run:

- the sign-up form's validator (`own_sign_in.clean_email`) accepts each
  plus-address;
- the team invite takes it (`InviteRequest.email` allows `+`);
- `invite_domains.address_key` keeps the `+tag`, so the five addresses stay
  five people;
- accepting the invite works, which needs the account's stored address to
  equal the invited one exactly;
- the stored address comes back unchanged.

Cognito, which holds the deployed accounts, is not part of the local run. It
accepts `+` in email attributes, but the harness doesn't verify that.

## Email

Each run starts its own **Mailpit**, a local fake mail server, and every
email the local Library sends is delivered to it. No secret is needed and
nothing leaves the machine.

- The harness starts Mailpit on two free loopback ports (SMTP, and HTTP for
  its API and web page) with its messages in the run dir, and stops it at the
  end. It uses the `mailpit` program when it is on PATH (`brew install
  mailpit`), else `docker run axllent/mailpit` with both ports published on
  127.0.0.1 (docker is looked for on PATH, then in `~/.docker/bin`,
  `/Applications/Docker.app/Contents/Resources/bin`, `/usr/local/bin` and
  `/opt/homebrew/bin`). With neither, the run is blocked and says so. Runs in
  parallel each get their own instance (the container is named after the run).
- The Library gets `BRINDLE_SMTP_HOST=127.0.0.1` and `BRINDLE_SMTP_PORT`:
  pawdelta-web's `mail.py` then sends plain SMTP to that loopback port, with no
  login. Any other host sends nothing.
- The cases' email checks read what Mailpit received, from
  `GET /api/v1/messages`: the recipient's address, the exact subject, and the
  count (`uc03`, `uc04`, `uc06`, `uc22`: one "A plan was assigned to you on
  brindle"; `uc34`: still one after each action is sent twice; `uc01`, `uc05`,
  `uc09`, `uc10`, `uc14`: none about the plan; `plus-address`: one invite at
  each plus-address).
- The harness also records every send attempt in `mail.jsonl` in the run dir
  (recipient, subject, whether it went, and where to). The report lists each
  attempt from it.

**Real Workspace SMTP instead**: `run.py --real-smtp` with
`BRINDLE_SMTP_PASSWORD` (and `BRINDLE_SMTP_USER` / `BRINDLE_SMTP_LOGIN` if they
differ from the server's defaults) in the environment. That is the Google
Workspace app password the deployed Library reads from SSM. The two are
exclusive: without the flag Mailpit is used even when those variables are set,
and they are not passed to the server. With it, no Mailpit starts, the email
checks read `mail.jsonl` (no inbox can be read), and the report gives the Gmail
search for each message, for example
`to:<PLAN_E2E_EMAIL>+pe2e-mate1 subject:"You're invited to join ..." after:2026/12/07`.
Put your base address's local part and host back in before searching.

**What Mailpit does not verify**: delivery through the production mail
provider (Google Workspace SMTP, its login and TLS) and arrival in a real
inbox.

### Running Mailpit by hand

To look at the mail yourself, or to try the server's mail outside a run:

```
mailpit --smtp 127.0.0.1:1025 --listen 127.0.0.1:8025
# or: docker run --rm -p 127.0.0.1:1025:1025 -p 127.0.0.1:8025:8025 axllent/mailpit
```

Open <http://127.0.0.1:8025> to read every message it caught, or ask its API:
`curl -s http://127.0.0.1:8025/api/v1/messages`. A pawdelta-web server started
with `BRINDLE_SMTP_HOST=127.0.0.1 BRINDLE_SMTP_PORT=1025` sends there. A
harness run's own Mailpit is up while the run is: its web address is in the
run dir's `logs/mailpit.log` ("accessible via http://..."). It stops, with
everything else, when the run ends, `--keep` or not.
