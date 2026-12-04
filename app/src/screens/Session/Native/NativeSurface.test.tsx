import { act, fireEvent, render } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";
import type { DaemonClient } from "../../../api/client";
import { DaemonContext } from "../../../api/context";
import type { AgentDTO } from "../../../api/schema";
import type { NativeEvent } from "./events";
import { FAILED } from "./fixtures";
import { NativeSurface } from "./NativeSurface";

afterEach(() => vi.unstubAllGlobals());

const last = FAILED[FAILED.length - 1];
// brindle holds the request after a 429: Retry now can release that wait.
const HELD: NativeEvent[] = [...FAILED, { v: 1, seq: last.seq + 1, ts: last.ts + 1, type: "backoff", attempt: 2, of: 5, wait_seconds: 30, reason: "HTTP 429", id: "r1" }];

function follow(events: NativeEvent[]) {
  class FakeSocket {
    onopen: ((ev: unknown) => void) | null = null;
    onmessage: ((ev: { data: unknown }) => void) | null = null;
    onclose: ((ev: { code: number }) => void) | null = null;
    onerror: ((ev: unknown) => void) | null = null;
    constructor(readonly url: string) {
      queueMicrotask(() => this.onopen?.({}));
    }
    send() {
      this.onmessage?.({ data: JSON.stringify({ type: "agent_events", agent_id: "n1", events, deltas: [] }) });
    }
    close() {}
  }
  vi.stubGlobal("WebSocket", FakeSocket);
}

// Retry now waits for brindle's answer: one release at a time, a failed one offered again,
// and a released wait stops counting down, even before the resent request's reply arrives.
it("Retry now releases the held request once and says so, or that it failed", async () => {
  follow(HELD);
  const answers: { resolve: (v: { delivered: boolean }) => void; reject: (e: Error) => void }[] = [];
  const resendNative = vi.fn(() => new Promise<{ delivered: boolean }>((resolve, reject) => answers.push({ resolve, reject })));
  const client = { token: "t", eventsUrl: () => "ws://d/v1/events", resendNative } as unknown as DaemonClient;
  const agent = { id: "n1", provider: "native", surface: "native", status: "processing", route: "Bedrock us-east-1" } as AgentDTO;
  const shown = render(
    <DaemonContext.Provider value={client}>
      <NativeSurface agent={agent} name="developer" recovery={{ resume: async () => {} }} />
    </DaemonContext.Provider>,
  );
  const line = await shown.findByTestId("resending");
  const retry = () => shown.getByRole("button", { name: "Retry now" });
  fireEvent.click(retry());
  fireEvent.click(retry());                                     // still on its way: not sent twice
  expect(line.dataset.state).toBe("sending");
  await act(async () => answers[0].reject(new Error("daemon down")));
  expect(line.dataset.state).toBe("failed");
  fireEvent.click(retry());
  await act(async () => answers[1].resolve({ delivered: true }));
  expect(line.dataset.state).toBe("sent");
  expect(shown.queryByRole("button", { name: "Retry now" })).toBeNull();
  expect(resendNative.mock.calls).toEqual([["n1", "r1"], ["n1", "r1"]]);
  shown.unmount();
});
