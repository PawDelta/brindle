/* The lead's events for the drawn-session demo (preview.tsx scene session-native-demo, dev only), in the
   order the capture (session-demo-capture.mjs) lets them arrive: window.demo.feed(n, upTo) shows the first
   n events, and streams the first `upTo` characters of event n+1's reply when that is an assistant event. */

import type { NativeDelta, NativeEvent } from "../src/screens/Session/Native/events";
import { log } from "../src/screens/Session/Native/fixtures";

type Draft = Parameters<typeof log>[0][number];
const call = (id: string, name: string, args: Record<string, unknown>, at: number): Draft => ({ type: "tool_call", id, name, arguments: args, at });
const result = (id: string, name: string, content: string, at: number, isError = false): Draft => ({ type: "tool_result", tool_call_id: id, name, content, is_error: isError, at });
const said = (content: string, at: number, stop = "tool_use"): Draft => ({ type: "assistant", content, stop_reason: stop, tool_calls: [], at });

export const ASK = "`test_rollup_totals` fails since the currency change landed. Can you find out why and fix it? Keep the public API as it is.";

const OLD = `        amount = sum(line.amount for line in lines)
        return round(Decimal(amount), 2)
`;
const NEW = `        cents = sum(line.amount_cents for line in lines)
        return Decimal(cents) / 100
`;

const SUMMARY = `Fixed. The test passes now, and a developer is adding a regression test for the currency filter on its own branch.

**What changed**

- \`Rollup.total()\` sums \`amount_cents\` (integers) and builds one \`Decimal\`, so totals are exact.
- The test compares against \`Decimal("10.30")\` rather than a float.
- The public API is untouched: \`invoice.py\` and \`export.py\` already format a \`Decimal\`.`;

/* Index (1-based) of the event after which the worker's row arrives in the sidebar. */
export const WORKER_AFTER = 15;

export const DEMO: NativeEvent[] = log([
  { type: "turn_start", content: ASK, at: 0 },
  said("I'll read the rollup and its tests first, then run the failing test to see the actual values.", 1),
  call("r0", "Read", { path: "billing/rollup.py" }, 2),
  result("r0", "Read", "1\t# billing/rollup.py", 3),
  call("r1", "Read", { path: "tests/test_rollup.py" }, 4),
  result("r1", "Read", "1\t# tests/test_rollup.py", 5),
  call("t1", "Bash", { command: "pytest tests/test_rollup.py -q" }, 6),
  result("t1", "Bash", "F.........\nFAILED tests/test_rollup.py::test_rollup_totals - assert 10.299999 == 10.30\n1 failed, 9 passed in 0.41s\n[exit code 1]", 8, true),
  said("The rollup sums float amounts and rounds at the end, so `10.10 + 0.20` lands on `10.299999…`. I'll sum the integer cents instead and convert once.", 9),
  call("e1", "Edit", { path: "billing/rollup.py", old_string: OLD, new_string: NEW }, 10),
  result("e1", "Edit", "edited billing/rollup.py: 1 replacement from line 38", 11),
  call("e2", "Edit", { path: "tests/test_rollup.py", old_string: "    assert total == 10.30\n", new_string: '    assert total == Decimal("10.30")\n' }, 12),
  result("e2", "Edit", "edited tests/test_rollup.py: 1 replacement from line 12", 13),
  call("a1", "assign", { task: "Add a regression test for the currency filter in billing/export.py", weight: "light" }, 14),
  result("a1", "assign", "Started worker a7aaa807 (developer) in workspace pawdelta/desktop-ux-revamp on branch desktop/ux-revamp.", 15),
  call("t2", "Bash", { command: "pytest -q" }, 16),
  result("t2", "Bash", "214 passed in 2.10s", 19),
  said(SUMMARY, 20, "end_turn"),
  { type: "turn_end", reason: "done", steps: 9, at: 20 },
] as Draft[], Math.floor(Date.now() / 1000));

const PIECE = 5;
export const stream = (text: string, after: number, upTo: number): NativeDelta[] =>
  (text.slice(0, upTo).match(new RegExp(`.{1,${PIECE}}`, "gs")) ?? []).filter((p, i, all) => i < all.length - 1 || p.length === PIECE || upTo >= text.length).map((piece, i) => ({ v: 1, type: "delta", after, dseq: i + 1, ts: 0, text: piece }));
