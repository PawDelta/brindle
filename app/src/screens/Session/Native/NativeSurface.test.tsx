import { act, cleanup, fireEvent, render, waitFor, within } from "@testing-library/react";
import { useLayoutEffect, useRef } from "react";
import { afterEach, expect, it, vi } from "vitest";
import type { DaemonClient } from "../../../api/client";
import { DaemonContext } from "../../../api/context";
import type { AgentDTO } from "../../../api/schema";
import type { NativeEvent } from "./events";
import { DaemonError } from "../../../api/errors";
import { createAppStore } from "../../../store/store";
import { StoreContext } from "../../../store/useStore";
import { FAILED, STOPPED, WORKING } from "./fixtures";
import { NativeSurface, ReadOnlySurface } from "./NativeSurface";

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});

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

it.each([
  ["aws", "brindle login"],
  ["key", "MY_MODEL_KEY"],
  ["endpoint", null],
] as const)("offers Continue for a stopped %s turn", async (credential, instruction) => {
  follow(STOPPED.map((event) => credential !== "endpoint" && event.type === "error"
    ? { ...event, kind: "CredentialError", credential, key_env: credential === "key" ? instruction ?? undefined : undefined }
    : event));
  const client = { token: "t", eventsUrl: () => "ws://d/v1/events" } as unknown as DaemonClient;
  const agent = { id: "n1", provider: "native", surface: "native",
    status: credential === "endpoint" ? "exited" : "paused" } as AgentDTO;
  const resume = vi.fn(async () => {});
  const shown = render(
    <DaemonContext.Provider value={client}>
      <NativeSurface agent={agent} name="developer" recovery={{ resume, busy: false }} />
    </DaemonContext.Provider>,
  );

  const card = await shown.findByTestId("stopped");
  expect(card.dataset.state).toBe(credential === "endpoint" ? "stopped" : "credentials");
  if (instruction) expect(card.querySelector("code")?.textContent).toBe(instruction);
  fireEvent.click(within(card).getByRole("button", { name: "Continue" }));
  expect(resume).toHaveBeenCalledOnce();
  shown.unmount();
});

function held() {
  follow(HELD);
  const answers: { resolve: (v: { delivered: boolean }) => void; reject: (e: Error) => void }[] = [];
  const resendNative = vi.fn(() => new Promise<{ delivered: boolean }>((resolve, reject) => answers.push({ resolve, reject })));
  const client = { token: "t", eventsUrl: () => "ws://d/v1/events", resendNative } as unknown as DaemonClient;
  const agent = { id: "n1", provider: "native", surface: "native", status: "processing", route: "Bedrock us-east-1" } as AgentDTO;
  const shown = render(
    <DaemonContext.Provider value={client}>
      <NativeSurface agent={agent} name="developer" recovery={{ resume: async () => {}, busy: false }} />
    </DaemonContext.Provider>,
  );
  return { shown, answers, resendNative };
}

// Retry now waits for brindle's answer: one release at a time, a failed one offered again,
// and a released wait stops counting down, even before the resent request's reply arrives.
it("Retry now releases the held request once and says so, or that it failed", async () => {
  const { shown, answers, resendNative } = held();
  const line = await shown.findByTestId("resending");
  const hurry = () => shown.getByRole("button", { name: "Retry now" });
  fireEvent.click(hurry());
  fireEvent.click(hurry());                                     // still on its way: not sent twice
  expect(line.dataset.state).toBe("sending");
  await act(async () => answers[0].reject(new Error("daemon down")));
  expect(line.dataset.state).toBe("failed");
  fireEvent.click(hurry());
  await act(async () => answers[1].resolve({ delivered: true }));
  expect(line.dataset.state).toBe("sent");
  expect(shown.queryByRole("button", { name: "Retry now" })).toBeNull();
  expect(resendNative.mock.calls).toEqual([["n1", "r1"], ["n1", "r1"]]);
  shown.unmount();
});

// Not delivered: brindle held no such wait (a daemon restart lost it), and the runner keeps its
// own deadline. The countdown stays, never "resending now".
it("Retry now that brindle couldn't deliver leaves the wait counting down", async () => {
  const { shown, answers } = held();
  const line = await shown.findByTestId("resending");
  fireEvent.click(shown.getByRole("button", { name: "Retry now" }));
  await act(async () => answers[0].resolve({ delivered: false }));
  expect(line.dataset.state).toBe("unconfirmed");
  expect(shown.queryByRole("button", { name: "Retry now" })).toBeNull();
  shown.unmount();
});

// -- a teammate's transcript, read through a channel: withdrawn when the reader loses access -------

const CONV = "c_search";
const channel = { conv: CONV, type: "channel", name: "search" };
const chatState = (over: Record<string, unknown> = {}) => ({
  type: "chat_state" as const,
  state: { on: true, org: "o1", me: { sub: "u_me" }, conversations: [channel], ...over },
});

function transcript(read: ReturnType<typeof vi.fn>) {
  const store = createAppStore();
  store.dispatch(chatState());
  const client = { chatSessionLog: read } as unknown as DaemonClient;
  const view = render(
    <StoreContext.Provider value={store}>
      <ReadOnlySurface client={client} owner="u_maya" device="d1" session="s1" via={CONV} title="cache" />
    </StoreContext.Provider>,
  );
  const surface = () => view.getByTestId("read-only-surface");
  return { store, view, surface, shown: () => view.queryAllByTestId("turn").length > 0 };
}
const loaded = () => vi.fn(async () => ({ events: WORKING as unknown as Record<string, unknown>[], head: WORKING.length, more: false }));

// Removed from the channel, signed out, or the channel gone private: what was read is not shown any more,
// and a read still on its way adds nothing back.
it.each([
  ["removed from the channel", () => ({ type: "chat_conv" as const, conv: CONV, row: null })],
  ["signed out", () => chatState({ on: false, conversations: [], me: undefined })],
])("withdraw_transcript: the transcript is withdrawn when the reader is %s", async (_why, revoke) => {
  const read = loaded();
  const { store, view, surface, shown } = transcript(read);
  await waitFor(() => expect(surface().dataset.state).toBe("loaded"));
  expect(shown()).toBe(true);

  act(() => store.dispatch(revoke()));
  expect(surface().dataset.state).toBe("withdrawn");
  expect(shown()).toBe(false);
  expect(view.getByRole("button", { name: "Refresh" })).toHaveProperty("disabled", true);
  expect(read).toHaveBeenCalledTimes(1);
});

it("withdraw_transcript: a read begun before the access went is dropped when it answers", async () => {
  let answer: (page: unknown) => void = () => {};
  const read = vi.fn(() => new Promise((resolve) => { answer = resolve; }));
  const { store, surface, shown } = transcript(read);
  await waitFor(() => expect(read).toHaveBeenCalledOnce());

  act(() => store.dispatch({ type: "chat_conv", conv: CONV, row: null }));
  await act(async () => answer({ events: WORKING, head: WORKING.length, more: false }));
  expect(surface().dataset.state).toBe("withdrawn");
  expect(shown()).toBe(false);
});

it.each([1, WORKING.length])("withdraw_transcript: refreshed log of length %i replaces the old turns", async (head) => {
  let recreated = false;
  let release!: () => void;
  const pending = new Promise<void>((resolve) => { release = resolve; });
  const read = vi.fn(async (_owner, _device, _session, { after }) => {
    if (!recreated) return { events: WORKING, head: WORKING.length, more: false };
    if (after) return { events: [], head, more: false };
    await pending;
    return { events: WORKING.slice(0, head).map((e) => ({ ...e, content: "new task" })), head, more: false };
  });
  const { view, surface, shown } = transcript(read);
  await waitFor(() => expect(surface().dataset.state).toBe("loaded"));
  expect(shown()).toBe(true);
  recreated = true;
  await act(async () => { fireEvent.click(view.getByRole("button", { name: "Refresh" })); });
  expect(shown()).toBe(false);
  await act(async () => release());
  expect(surface().dataset.state).toBe("loaded");
  expect(view.getAllByTestId("turn")[0].textContent).toContain("new task");
});

// A refused Refresh (the channel no longer lets this reader read it) clears what was read; a refresh that
// merely failed (the daemon unreachable) keeps it.
it.each([[403, false], [404, false], [500, true]])("withdraw_transcript: a refresh answered %i keeps the transcript: %s", async (status, kept) => {
  const read = loaded();
  const { view, surface, shown } = transcript(read);
  await waitFor(() => expect(surface().dataset.state).toBe("loaded"));

  read.mockRejectedValueOnce(new DaemonError("forbidden", "no", status));
  fireEvent.click(view.getByRole("button", { name: "Refresh" }));
  await waitFor(() => expect(surface().dataset.state).not.toBe("loading"));
  expect(shown()).toBe(kept);
  expect(surface().dataset.state).toBe(kept ? "failed" : "withdrawn");
});

// The same channel and reader across another organization, or another reader on the same channel: what was
// read is cleared in the same commit (not after an effect) and read again as the new reader (here refused).
it.each([
  ["another organization", { org: "o2" }],
  ["another reader", { me: { sub: "u_other" } }],
])("withdraw_transcript: %s never sees the previous transcript", async (_why, change) => {
  const read = loaded();
  const { store, view, surface } = transcript(read);
  await waitFor(() => expect(surface().dataset.state).toBe("loaded"));

  read.mockRejectedValueOnce(new DaemonError("forbidden", "no", 403));
  act(() => store.dispatch(chatState(change)));
  expect(view.queryAllByTestId("turn")).toHaveLength(0);
  await waitFor(() => expect(surface().dataset.state).toBe("withdrawn"));
  expect(read).toHaveBeenCalledTimes(2);
});

// The organization turns Supervisor transcripts off while the reader is still in the channel: the open log is
// withdrawn at once (not at the next refresh), and a page still on its way adds nothing. Not saying either
// way (no settings sent) is not a revocation.
it("log_revocation: turning transcripts off withdraws an open log and a pending page", async () => {
  let answer: (page: unknown) => void = () => {};
  const read = loaded();
  const { store, view, surface, shown } = transcript(read);
  act(() => store.dispatch(chatState({ settings: { transcripts: true } })));
  await waitFor(() => expect(surface().dataset.state).toBe("loaded"));
  expect(shown()).toBe(true);

  read.mockReturnValueOnce(new Promise((resolve) => { answer = resolve; }) as never);
  fireEvent.click(view.getByRole("button", { name: "Refresh" }));
  await waitFor(() => expect(read).toHaveBeenCalledTimes(2));

  act(() => store.dispatch(chatState({ settings: { transcripts: false } })));
  expect(surface().dataset.state).toBe("withdrawn");
  expect(shown()).toBe(false);
  await act(async () => answer({ events: WORKING, head: WORKING.length + 5, more: false }));
  expect(surface().dataset.state).toBe("withdrawn");
  expect(shown()).toBe(false);
  expect(view.getByRole("button", { name: "Refresh" })).toHaveProperty("disabled", true);
});

it("log_revocation: settings that say nothing about transcripts leave the log open", async () => {
  const { store, surface, shown } = transcript(loaded());
  await waitFor(() => expect(surface().dataset.state).toBe("loaded"));
  act(() => store.dispatch(chatState({ settings: { team_chat: true } })));
  expect(surface().dataset.state).toBe("loaded");
  expect(shown()).toBe(true);
});

// The same reader moving to another channel they are in, for the same session: the first channel's turns are
// gone in the commit that shows the second, while its read is still pending.
it("withdraw_transcript: another channel's transcript replaces the first without showing its turns", async () => {
  const read = loaded();
  const store = createAppStore();
  store.dispatch(chatState({ conversations: [channel, { conv: "c_ui", type: "channel", name: "ui" }] }));
  const client = { chatSessionLog: read } as unknown as DaemonClient;
  const committed: number[] = [];
  function Host({ via }: { via: string }) {
    const box = useRef<HTMLDivElement>(null);
    // Runs after the child's commit, before any passive effect of it.
    useLayoutEffect(() => { committed.push(box.current!.querySelectorAll('[data-testid="turn"]').length); }, [via]);
    return <div ref={box}><ReadOnlySurface client={client} owner="u_maya" device="d1" session="s1" via={via} title="cache" /></div>;
  }
  const view = render(<StoreContext.Provider value={store}><Host via={CONV} /></StoreContext.Provider>);
  await waitFor(() => expect(view.getByTestId("read-only-surface").dataset.state).toBe("loaded"));

  read.mockReturnValueOnce(new Promise(() => {}));
  view.rerender(<StoreContext.Provider value={store}><Host via="c_ui" /></StoreContext.Provider>);
  expect(committed[committed.length - 1]).toBe(0);
  expect(read).toHaveBeenCalledTimes(2);
  expect(view.getByTestId("read-only-surface").dataset.state).toBe("loading");
});
