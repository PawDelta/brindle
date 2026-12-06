/* Native event logs for tests and app/shots: the round-3 design's scenes
   (design native-view-r3) written as the transcript events the loop records. */

import type { NativeEvent } from "./events";

type Draft = NativeEvent extends infer E ? (E extends NativeEvent ? Omit<E, "v" | "seq" | "ts"> & { at?: number } : never) : never;

/* Events in order, numbered from `seq`, `at` seconds after `start` unless an event names its own. */
export function log(drafts: Draft[], start = 1_764_756_000, seq = 1): NativeEvent[] {
  let t = start;
  return drafts.map((d, i) => {
    const { at, ...rest } = d as Draft & { at?: number };
    t = at !== undefined ? start + at : t + 0.3;
    return { v: 1, seq: seq + i, ts: t, ...rest } as NativeEvent;
  });
}

const ASK = "`test_rollup_totals` fails since the currency change landed. Can you find out why and fix it? Keep the public API as it is.";

const DIFF_OLD = `    def total(self, lines: list[Line]) -> Decimal:
        """The invoice total, exact to the cent."""
        amount = sum(line.amount for line in lines)
        return round(Decimal(amount), 2)
`;
const DIFF_NEW = `    def total(self, lines: list[Line]) -> Decimal:
        """The invoice total, exact to the cent."""
        cents = sum(line.amount_cents for line in lines)
        return Decimal(cents) / 100
`;

const call = (id: string, name: string, args: Record<string, unknown>, at?: number): Draft => ({ type: "tool_call", id, name, arguments: args, at });
const result = (id: string, name: string, content: string, isError = false, at?: number): Draft => ({ type: "tool_result", tool_call_id: id, name, content, is_error: isError, at });
const said = (content: string, at?: number): Draft => ({ type: "assistant", content, stop_reason: "tool_use", tool_calls: [], at });

/* Reading, a failing test, and what the agent made of it. */
const LOOK: Draft[] = [
  said("I'll read the rollup and its tests first, then run the failing test to see the actual values.", 2),
  ...["billing/rollup.py", "tests/test_rollup.py", "billing/money.py", "billing/invoice.py", "billing/export.py", "tests/conftest.py"].flatMap((p, i) => [call(`r${i}`, "Read", { path: p }), result(`r${i}`, "Read", `1\t# ${p}`)]),
  call("t1", "Bash", { command: "pytest tests/test_rollup.py -q" }, 4),
  result("t1", "Bash", "F.........\nFAILED tests/test_rollup.py::test_rollup_totals - assert 10.299999 == 10.30\n1 failed, 9 passed in 0.41s\n[exit code 1]", true, 5.4),
  said("The rollup sums float amounts and rounds at the end, so `10.10 + 0.20` lands on `10.299999…`. I'll sum the integer cents instead and convert once.", 6),
];

const EDITS: Draft[] = [
  call("e1", "Edit", { path: "billing/rollup.py", old_string: DIFF_OLD, new_string: DIFF_NEW }, 7),
  result("e1", "Edit", "edited billing/rollup.py: 1 replacement from line 38"),
  call("e2", "Edit", { path: "tests/test_rollup.py", old_string: "    assert total == 10.30\n", new_string: '    assert total == Decimal("10.30")\n' }),
  result("e2", "Edit", "edited tests/test_rollup.py: 1 replacement from line 12"),
];

const SUMMARY = `Fixed. The test now passes, along with the rest of the suite.

**What changed**

- \`Rollup.total()\` sums \`amount_cents\` (integers) and builds one \`Decimal\`, so totals are exact.
- The test compares against \`Decimal("10.30")\` rather than a float.
- No caller relied on the float: \`invoice.py\` and \`export.py\` already format a \`Decimal\`.`;

/* A finished turn, and a second one waiting on a permission to push. */
export const WAITING = log([
  { type: "turn_start", content: ASK, at: 0 },
  ...LOOK,
  ...EDITS,
  call("t2", "Bash", { command: "pytest -q" }, 8),
  result("t2", "Bash", "214 passed in 2.10s", false, 10.1),
  { type: "assistant", content: SUMMARY, stop_reason: "end_turn", tool_calls: [], at: 12 },
  { type: "turn_end", reason: "done", steps: 7, at: 12 },
  { type: "turn_start", content: "Great, commit it and push the branch.", at: 60 },
  call("g1", "Bash", { command: 'git commit -am "Fix rollup totals: sum cents, not floats"' }, 61),
  result("g1", "Bash", "[fix/rollup-rounding a41c9e2] Fix rollup totals: sum cents, not floats\n 2 files changed, 3 insertions(+), 3 deletions(-)"),
  said("Committed as `a41c9e2`. Pushing `fix/rollup-rounding` now.", 62),
  call("g2", "Bash", { command: "git push origin fix/rollup-rounding" }),
  {
    type: "permission_request",
    id: "5f1c2a9e0b7d4c13",
    tool: "Bash",
    command: "git push origin fix/rollup-rounding",
    via: "app",
    tool_call_id: "g2",
    name: "Bash",
    arguments: { command: "git push origin fix/rollup-rounding" },
  },
]);

/* An edit held for the app, as the loop records it (native/loop._ask_app): the request's
   own id, and the path as the agent gave it, relative to its worktree. */
export const EDIT_HELD = log([
  { type: "turn_start", content: ASK, at: 0 },
  call("e1", "Edit", { path: "billing/rollup.py", old_string: DIFF_OLD, new_string: DIFF_NEW }, 1),
  {
    type: "permission_request",
    id: "a3f09c1d2e4b5a67",
    tool: "Edit",
    pattern: "billing/rollup.py",
    via: "app",
    tool_call_id: "e1",
    name: "Edit",
    arguments: { path: "billing/rollup.py", old_string: DIFF_OLD, new_string: DIFF_NEW },
  },
]);

/* A command running. */
export const WORKING = log([
  { type: "turn_start", content: ASK, at: 0 },
  ...LOOK,
  ...EDITS,
  call("t2", "Bash", { command: "pytest -q" }, 8),
]);

/* A failed edit the agent recovered from, then the endpoint failing until it stopped. */
const FAILING: Draft[] = [
  { type: "turn_start", content: ASK, at: 0 },
  ...LOOK,
  call("e0", "Edit", { path: "billing/rollup.py", old_string: DIFF_OLD, new_string: DIFF_NEW }, 7),
  result("e0", "Edit", "old_string was not found in the file. It must match exactly, including whitespace.", true),
  call("r9", "Read", { path: "billing/rollup.py" }),
  result("r9", "Read", "1\t# billing/rollup.py"),
  ...EDITS,
];
export const FAILED = log(FAILING);
export const STOPPED = log([
  ...FAILING,
  { type: "error", kind: "ClientError", message: "couldn't reach http://localhost:11434/v1/chat/completions: [Errno 61] Connection refused", at: 40 },
  { type: "turn_end", reason: "error", steps: 12, at: 40 },
]);

/* 47 minutes in: earlier turns, the context summarised, a report from a worker, work going on. */
export const LONG = log([
  { type: "turn_start", content: "Add CSV export to the invoice list.", at: 0 },
  call("a1", "Read", { path: "billing/invoice.py" }),
  result("a1", "Read", "1\t# billing/invoice.py"),
  { type: "assistant", content: "Planned: an export endpoint and a button on the list.", stop_reason: "end_turn", tool_calls: [], at: 30 },
  { type: "turn_end", reason: "done", steps: 2, at: 30 },
  { type: "turn_start", content: "The export should respect the currency filter on the list.", at: 2340 },
  { type: "note", kind: "fold", text: "context folded: 212 messages summarized by the model", at: 2341 },
  call("a2", "assign", { task: "Make the CSV export take the list's active filters", weight: "medium" }, 2350),
  result("a2", "assign", "Started worker 5be07f13 (developer) in workspace 9d2c41aa on branch feat/invoice-csv.", false, 2405),
  { type: "assistant", content: "I've given this to developer on `feat/invoice-csv`. I'll check its work when it reports.", stop_reason: "end_turn", tool_calls: [], at: 2405 },
  { type: "turn_end", reason: "done", steps: 2, at: 2405 },
  {
    type: "turn_start",
    content: "<details><summary>Message from developer agent 5be07f13</summary>\n\nReply with the brindle send_message tool, to_agent_id=5be07f13\n\nThe export takes the list's active filters, currency included. 318 tests pass.\n</details>",
    at: 3000,
  },
  call("m0", "merge_workspace", { workspace: "9d2c41aa" }, 3001),
  result("m0", "merge_workspace", "Merged feat/invoice-csv into brindle/session-12 at 9c1e2f0 (checks passed).", false, 3060),
  call("m1", "Edit", { path: "billing/export.py", old_string: "rows = all_rows()\n", new_string: "rows = filtered(all_rows(), filters)\n" }, 3061),
  result("m1", "Edit", "edited billing/export.py: 1 replacement from line 27", false, 3062),
  { type: "assistant", content: "Merged. Export now downloads exactly the rows the list shows, in the list's order, with the currency filter applied.", stop_reason: "end_turn", tool_calls: [], at: 3130 },
  { type: "turn_end", reason: "done", steps: 2, at: 3130 },
  { type: "turn_start", content: "Have a reviewer look at the escaping before we ship.", at: 3200 },
  said("I'll ask a reviewer to check how fields with commas, quotes and line breaks are escaped.", 3201),
  call("v1", "Read", { path: "billing/export.py" }),
  result("v1", "Read", "1\t# billing/export.py"),
  call("v2", "assign", { agent_profile: "reviewer", task: "Check the CSV escaping in billing/export.py" }, 3202),
]);

/* A native lead (run-through 3b, bug 8): brindle's notice that a worker started and the worker's report,
   each with its sender on turn_start, then the person's own message. */
export const LEAD = log([
  { type: "turn_start", content: "Add a farewell line to app.py. Use one worker.", at: 0 },
  call("l1", "assign", { task: "Add a farewell line to app.py" }, 1),
  result("l1", "assign", "Started worker 0ca045c4 (developer) in workspace 7e1b09c2 on branch feat/farewell.", false, 3),
  { type: "assistant", content: "A worker is on it; I'll wait for its result.", stop_reason: "end_turn", tool_calls: [], at: 4 },
  { type: "turn_end", reason: "done", steps: 2, at: 4 },
  { type: "turn_start", content: "Started worker 0ca045c4 (developer) for task 54af50d5 on branch feat/farewell.", sender: "brindle", at: 5 },
  { type: "assistant", content: "Noted.", stop_reason: "end_turn", tool_calls: [], at: 6 },
  { type: "turn_end", reason: "done", steps: 1, at: 6 },
  { type: "turn_start", content: "0ca045c4 reported on branch feat/farewell: the farewell line is in app.py and the tests pass.", sender: "developer agent 0ca045c4", worker: { who: "developer", branch: "feat/farewell", seconds: 85 }, at: 90 },
  call("l2", "read_messages", {}, 91),
  result("l2", "read_messages", "0ca045c4: the farewell line is in app.py; 12 tests pass.", false, 93),
  { type: "assistant", content: "The worker finished: the farewell line is in app.py and the tests pass.", stop_reason: "end_turn", tool_calls: [], at: 94 },
  { type: "turn_end", reason: "done", steps: 2, at: 94 },
  { type: "turn_start", content: "Is the farewell in? Answer in one line.", at: 120 },
  { type: "assistant", content: "Yes: app.py prints the farewell line on exit.", stop_reason: "end_turn", tool_calls: [], at: 122 },
  { type: "turn_end", reason: "done", steps: 1, at: 122 },
]);

/* A lead session with all of brindle's behind-the-scenes traffic, as the lead now answers it (it
   doesn't narrate the hand-off): the start note, the worker's report, the review, the merge, the
   milestone, then the person's own question. */
export const BUSY = log([
  { type: "turn_start", content: "Add a farewell line to app.py. Use one worker.", sender: "person", at: 0 },
  call("b1", "assign", { task: "Add a farewell line to app.py" }, 1),
  result("b1", "assign", "Started worker 0ca045c4 (developer) in workspace 7e1b09c2 on branch feat/farewell.", false, 3),
  { type: "turn_end", reason: "done", steps: 1, at: 4 },
  { type: "turn_start", content: "Started worker 0ca045c4 (developer) for task 54af50d5 on branch feat/farewell.", sender: "brindle", at: 5 },
  { type: "assistant", content: "Noted.", stop_reason: "end_turn", tool_calls: [], at: 6 },
  { type: "turn_end", reason: "done", steps: 1, at: 6 },
  { type: "turn_start", content: "0ca045c4 reported on branch feat/farewell: the farewell line is in app.py and the tests pass.", sender: "developer agent 0ca045c4", worker: { who: "developer", branch: "feat/farewell", seconds: 85 }, at: 90 },
  call("b2", "read_messages", {}, 91),
  result("b2", "read_messages", "0ca045c4: the farewell line is in app.py; 12 tests pass.", false, 92),
  call("b3", "request_review", { workspace: "feat/farewell" }, 93),
  result("b3", "request_review", "Checks are running on feat/farewell; the reviewer starts when they finish.", false, 94),
  { type: "assistant", content: "Review requested.", stop_reason: "end_turn", tool_calls: [], at: 95 },
  { type: "turn_end", reason: "done", steps: 3, at: 95 },
  { type: "turn_start", content: "Review of feat/farewell (agent 0ca045c4): approved. Checks passed (4/4).", sender: "brindle", at: 160 },
  call("b4", "merge_workspace", { workspace: "feat/farewell" }, 161),
  result("b4", "merge_workspace", "Merged feat/farewell into brindle/session-71 (+3 -0).", false, 163),
  call("b5", "check_milestone", {}, 164),
  result("b5", "check_milestone", "Milestone 1 passed: uv run pytest tests/test_app.py -q", false, 166),
  { type: "assistant", content: "The farewell line is in app.py: reviewed, merged, and the tests pass.", stop_reason: "end_turn", tool_calls: [], at: 167 },
  { type: "turn_end", reason: "done", steps: 3, at: 167 },
  { type: "turn_start", content: "Milestone 1 passed. Every milestone has passed; brindle is auditing the goal.", sender: "brindle", at: 170 },
  { type: "assistant", content: "Noted.", stop_reason: "end_turn", tool_calls: [], at: 171 },
  { type: "turn_end", reason: "done", steps: 1, at: 171 },
  { type: "turn_start", content: "Is the farewell in? Answer in one line.", sender: "person", at: 200 },
  { type: "assistant", content: "Yes: app.py prints the farewell line on exit.", stop_reason: "end_turn", tool_calls: [], at: 202 },
  { type: "turn_end", reason: "done", steps: 1, at: 202 },
]);

const WORKER_TASK = `Add a farewell line to app.py, printed when the app exits.
Context: app.py's main() runs the CLI; exits go through sys.exit in three places (normal end, --help, and the error handler at line 41).
Register the farewell once with atexit so every exit path prints it exactly once, including error exits.
Keep the wording 'Goodbye from app.py' and print to stderr so piped output stays clean.
Files: app.py, tests/test_app.py. Add one test that runs main() with an error and asserts the farewell appears once.
Constraints: no new dependencies; don't touch cli/parser.py; keep Python 3.10 compatible.
Done when uv run pytest tests/test_app.py -q passes.`;

/* A worker's session: its task from brindle, its work, the review's findings (a fix round, as
   pipeline._send_back words it), the fix, and the verdict. */
export const WORKER_BUSY = log([
  { type: "turn_start", content: WORKER_TASK, sender: "brindle", at: 0 },
  call("w1", "Read", { path: "app.py" }, 1), result("w1", "Read", "1\timport sys", false, 2),
  call("w2", "Edit", { path: "app.py", old_string: "def main():", new_string: "def main():\n    atexit.register(farewell)" }, 3), result("w2", "Edit", "ok", false, 4),
  call("w3", "Bash", { command: "uv run pytest tests/test_app.py -q" }, 5), result("w3", "Bash", "12 passed in 0.31s", false, 8),
  { type: "assistant", content: "Added the farewell line; it prints on exit and the 12 tests pass.", stop_reason: "tool_use", tool_calls: [], at: 9 },
  call("w4", "report_result", { result: "the farewell line is in app.py and the tests pass" }, 10), result("w4", "report_result", "Reported. brindle will review feat/farewell.", false, 11),
  { type: "turn_end", reason: "done", steps: 5, at: 11 },
  { type: "turn_start", content: "Review of your branch (round 1 of 3) requested changes:\n\n1 finding: app.py:41 prints the farewell twice when the app exits with an error.\n\nFix what's valid, commit, and call report_result again; brindle will have it reviewed again.", sender: "reviewer agent 5d1e9a07", at: 120 },
  call("w5", "Read", { path: "app.py" }, 121), result("w5", "Read", "41\t    farewell()", false, 122),
  call("w6", "Edit", { path: "app.py", old_string: "    farewell()", new_string: "" }, 123), result("w6", "Edit", "ok", false, 124),
  call("w7", "Bash", { command: "uv run pytest tests/test_app.py -q" }, 125), result("w7", "Bash", "13 passed in 0.33s", false, 128),
  { type: "assistant", content: "Fixed: the farewell prints once, on error exits too. 13 tests pass.", stop_reason: "tool_use", tool_calls: [], at: 129 },
  call("w8", "report_result", { result: "review finding fixed" }, 130), result("w8", "report_result", "Reported. brindle will review feat/farewell.", false, 131),
  { type: "turn_end", reason: "done", steps: 5, at: 131 },
  { type: "turn_start", content: "Review of feat/farewell: approved. Merged into brindle/session-71.", sender: "brindle", at: 200 },
  { type: "assistant", content: "Noted.", stop_reason: "end_turn", tool_calls: [], at: 201 },
  { type: "turn_end", reason: "done", steps: 1, at: 201 },
]);
