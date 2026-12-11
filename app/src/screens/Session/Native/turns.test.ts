import { describe, expect, it } from "vitest";
import type { NativeEvent } from "./events";
import { LONG, STOPPED, WAITING, WORKER_BUSY, WORKING, log } from "./fixtures";
import { outcomeOf } from "./steps";
import { build, layout, pendingPermission, reduce, resendingOf, stopped, withDeltas, type Steps } from "./turns";

describe("native turns", () => {
  it("builds turns from an event log: steps per block, a report as a message, and the fold", () => {
    const c = build(LONG);
    expect(c.turns.map((t) => t.prompt?.from ?? null)).toEqual([null, null, "developer", null]);
    expect(c.turns[2].prompt?.text).toBe("The export takes the list's active filters, currency included. 318 tests pass.");
    // The context was summarised in the second turn: the first folds into the chip, the rule sits before the second.
    const { folded, summary, shown } = layout(c);
    expect(folded.map((t) => t.seq)).toEqual([c.turns[0].seq]);
    expect(summary?.text).toMatch(/212 messages/);
    expect(shown).toHaveLength(3);
    // The last turn is still running: said, then one block of a read and a message still out.
    const last = c.turns[3];
    expect(last.end).toBeNull();
    expect(last.items.map((i) => i.kind)).toEqual(["said", "steps"]);
    expect((last.items[1] as Steps).steps.map((s) => s.result === null)).toEqual([false, true]);
  });

  it("ends a turn on an endpoint error, and holds a call that waits on a permission", () => {
    const failed = build(STOPPED);
    expect(stopped(failed)).toMatchObject({ kind: "error", error: "ClientError" });
    // Its failed edit is a red result on its own row, in the same block as the reads that recovered it.
    const steps = failed.turns[0].items.flatMap((i) => (i.kind === "steps" ? i.steps : []));
    expect(steps.filter((s) => outcomeOf(s)?.kind === "fail").map((s) => s.id)).toEqual(["t1", "e0"]);

    const waiting = build(WAITING);
    expect(pendingPermission(waiting)?.id).toBe("g2");
    expect(stopped(waiting)).toBeNull();
  });

  it("takes each event and delta once, so a replay overlapping a follow changes nothing", () => {
    const once = build(WAITING.slice(0, 5));
    const again = WAITING.slice(0, 5).reduce(reduce, once);
    expect(again).toBe(once);
    const d = (dseq: number, text: string) => ({ v: 1, type: "delta" as const, after: once.seq, dseq, ts: 0, text });
    expect(withDeltas(once, [d(1, "Looking "), d(2, "at it"), d(1, "Looking ")]).live).toBe("Looking at it");
  });

  it("reads a review's verdict from brindle's note: the branch, and for changes how many and the first", () => {
    const lead = log([{ type: "turn_start", content: "Review of feat/farewell (agent 0ca045c4): approved. Checks passed (4/4).", sender: "brindle" }]);
    const notices = build(lead).turns.concat(build(WORKER_BUSY).turns).map((t) => t.prompt?.activity).filter((a) => a?.kind === "notice" && a.about === "review");
    expect(notices).toEqual([
      expect.objectContaining({ verdict: "approved", branch: "feat/farewell" }),
      expect.objectContaining({ verdict: "changes", branch: null, changes: 1, finding: expect.stringMatching(/^app\.py:41 /) }),
      expect.objectContaining({ verdict: "approved", branch: "feat/farewell" }),
    ]);
  });

  it("shows a backoff as a request being resent until the next event or streamed text", () => {
    const at = WORKING[WORKING.length - 1];
    const backoff: NativeEvent = { v: 1, seq: at.seq + 1, ts: at.ts + 1, type: "backoff", attempt: 2, of: 4, wait_seconds: 8, reason: "HTTP 429", id: "resend-1" };
    const c = build([...WORKING, backoff]);
    expect(resendingOf(c, "Bedrock us-east-1", backoff.ts - 0.1)?.inSeconds).toBe(8);
    expect(resendingOf(c, "Bedrock us-east-1", at.ts + 4)).toEqual({ id: "resend-1", route: "Bedrock us-east-1", status: "429", attempt: 2, of: 4, inSeconds: 5 });
    const sent = withDeltas(c, [{ v: 1, type: "delta", after: c.seq, dseq: 1, ts: at.ts + 9, text: "Reading" }]);
    expect(resendingOf(sent, "Bedrock us-east-1", at.ts + 9)).toBeNull();
    const answered: NativeEvent = { v: 1, seq: c.seq + 1, ts: at.ts + 9, type: "assistant", content: "ok" };
    expect(resendingOf(reduce(c, answered), "Bedrock us-east-1", at.ts + 9)).toBeNull();
  });
});
