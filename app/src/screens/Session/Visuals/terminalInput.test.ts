import { expect, it, vi } from "vitest";
import { withTypedWords } from "./terminalInput";

it("vouches for typed words before releasing Enter when the daemon takes 300 ms", async () => {
  vi.useFakeTimers();
  const events: string[] = [];
  const open = withTypedWords({
    visualTypedWords: async (_agent, words, expiresAt, _submittedAt, signal) => {
      await new Promise<void>(resolve => setTimeout(resolve, 300));
      const observed = !signal?.aborted && Date.now() / 1000 < expiresAt;
      if (observed && words) events.push(words);
      return { observed };
    },
  }, "root", () => ({
    write(data) { if (data === "\r") events.push(data); }, resize() {}, focus() {}, close() {},
  }));
  const view = open({ server: null, target: "%1" }, { cols: 80, rows: 24 }, {
    onData() {}, onExit() {}, onError() {},
  });
  try {
    for (const char of "use fable") view.write(char);
    view.write("\r");
    await vi.advanceTimersByTimeAsync(299);
    expect(events).toEqual([]);
    await vi.advanceTimersByTimeAsync(1);
    expect(events).toEqual(["use fable", "\r"]);
  } finally {
    view.close();
    vi.useRealTimers();
  }
});
