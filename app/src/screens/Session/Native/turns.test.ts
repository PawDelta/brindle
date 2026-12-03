import { describe, expect, it } from "vitest";
import { LONG, STOPPED, WAITING } from "./fixtures";
import { outcomeOf } from "./steps";
import { build, layout, pendingPermission, reduce, stopped, withDeltas, type Steps } from "./turns";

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
});
