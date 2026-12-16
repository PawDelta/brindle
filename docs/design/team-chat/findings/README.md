# Team chat browser journey findings

What the real-browser journeys (`scripts/team_chat_browser_journey.py`, specs in `app/e2e/real/`, journeys
in `app/e2e/real/journeys.json`) find, one file per journey: `<journey>.md`. A journey records a bug here
instead of fixing it.

## The format

Each finding is a `##` heading with its id and a one-line title, then one field per bullet, then the longer
parts under `###` headings. The script reads the heading and the bullets (`- <field>: <value>`), so keep
both as below.

```markdown
## F-<journey>-<n>: <one-line title>

- UC: UC-24, UC-25
- journey: <journey>
- browser: chromium | webkit
- step: <the step's title, as in the spec, without its finding mark>
- evidence: <trace or screenshot path, and the kept run folder with the server and daemon logs>
- suspected cause: <file and function, or "unknown">
- repo: brindle | pawdelta-web | both
- state: draft | open | fixed | not-a-bug

### Steps to reproduce

1. ...

### Expected

What spec.md's use case and mock.html's screen (its `data-screen`) say.

### Actual

What the browser showed, and the step's first error.

### Log

The server and daemon log lines around the failure.
```

- **id**: `F-<journey>-<n>`, `n` one more than the highest in the journey's file (the first is 1). Keep
  fixed and not-a-bug entries, so their ids are not given again.
- **state**: `draft` (written by the script, not yet triaged), `open` (a real bug, not yet fixed), `fixed`
  (fixed; its step passes) or `not-a-bug` (the step was wrong, or the spec allows it).

`fake-daemon.md` is not a journey's: it holds where the app's fake daemon answers a Team chat route unlike the
real daemon, in the same format. Its `### Actual` lists each difference as `` `<route>: <difference>` ``, which
`tests/test_fake_daemon_contract.py` requires of every difference it finds (its header says how).

## How the script uses it

- **Drafts.** A step with no finding mark that fails gets a draft in its journey's file (the journey whose
  spec it is in, or for `team-chat.real.ts` the journey of its first use case): a new id, the step, its use
  cases, the browser, the first error, the trace path under `app/e2e/out-real/<engine>-.../`, the kept run
  folder and the last 30 lines of the server's and each daemon's log. A failure that already has a `draft`
  or `open` entry for the same step and browser gets no second draft. A draft keeps the run failing until it
  is triaged: fill in steps to reproduce, expected, suspected cause and repo and set `state: open`, or delete
  it because the test was wrong (and fix the test).
- **Known marks.** Once a finding is `open`, end its step's title in the spec with the id in brackets:
  `"UC-24 [permission, inbox] only the owner has Allow (F-inbox-supervisors-2)"`. With
  `--allow-known-findings`, a marked step that fails is reported KNOWN, not PASS, and the run does not fail
  for it. A mark is an error when the run is without `--allow-known-findings`, when the journey's file has no
  entry with that id in `state: open`, or when the marked step passes: then the bug is fixed, so set the
  entry's `state: fixed` and take the mark off the step.
- **Coverage.** `--all` fails for each use case of spec.md section 1 that names a mock-up screen (except
  UC-80) with no step in any spec. `--list` prints each such use case with its journey, its spec and the
  steps that cover it.

## Lessons from phase 1

- **Run one browser journey at a time on a laptop.** When four ran together, the load average reached 40 to 140, and WebKit died in setup (a webServer or beforeAll timeout, "Navigation cancelled") before running any step. A failure of that kind is the machine, not the product: never record it as a finding.
- **Check that a run is still alive before waiting on it.** Workers waited an hour on a `tail -f` of a run that had already ended. Read the output, or `pgrep` the journey, instead.
- **Nothing in a journey touches the network.** A fixture that needs a remote uses a local bare repo. A real-looking address such as github.com/... may only be data that a link matches, or an origin the harness serves from a local bare repo (`stand_in_origin`, fetch only), never one git reaches over the network. The daemons' `GIT_ALLOW_PROTOCOL` refuses every network transport.
- **Raise rate limits only for parts that don't test them.** `BRINDLE_E2E_RATE_LIMIT_SCALE` multiplies the server's limits for those parts. The part that proves a limit bug keeps the real limits.
- **Make concurrent requests from the driver, not the page.** A browser sends at most 6 requests to one host at a time, so a page can't reproduce a burst of 20 reads.
- **Check the result on the other person's screen, not only the clicker's.** An optimistic "Asked" passed in Chromium only because the step checked before the server's 404 came back.
- **Where spec.md and the mock disagree about a screen, the mock wins** (decisions.md).
- **Each journey's driver code lives in its own block or module.** When every journey edited one shared harness file, every merge needed a conflict round.
