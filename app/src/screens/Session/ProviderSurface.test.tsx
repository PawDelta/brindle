import { act, render, waitFor, within } from "@testing-library/react";
import { expect, it, vi } from "vitest";
import type { DaemonClient } from "../../api/client";
import { DaemonContext } from "../../api/context";
import { PtyViewsProvider, type PtyViewHandlers, type PtyViews } from "../../api/ptyView";
import type { AgentDTO } from "../../api/schema";
import { WAITING } from "./Native/fixtures";
import { ProviderSurface, surfaceCard } from "./ProviderSurface";
const xterms = vi.hoisted(() => [] as import("@xterm/xterm").Terminal[]);
vi.mock("@xterm/xterm", async (original) => {
  const real = await original<typeof import("@xterm/xterm")>();
  return { ...real, Terminal: class extends real.Terminal { constructor(...a: ConstructorParameters<typeof real.Terminal>) { super(...a); xterms.push(this); } } };
});
// The real xterm.js: its answers to tmux's queries reach the same observer as the person's keys.
it("typed_words_reach_the_engine", async () => {
  vi.stubGlobal("matchMedia", () => ({ matches: false, addListener() {}, removeListener() {}, addEventListener() {}, removeEventListener() {} }));
  const agent = { id: "sup1", provider: "claude", status: "idle", window: "s:@1", tmux_server: "brindle" } as AgentDTO;
  const vouched: [string | null, boolean][] = [], written: string[] = [], attached: string[] = [];
  const client = { meta: async () => ({ visuals: true }), agent: async () => agent, sessionAttached: (id: string) => attached.push(id),
    activePing: () => ({ send: async () => ({ ok: true }) }),
    transcript: async () => ({ cursor: "history:3", reset: true, messages: [
      { role: "user", text: "Keep my earlier request", history: true },
      { role: "restart", text: "", history: true },
      { role: "assistant", text: "Only in the live terminal" },
    ] }),
    visualTypedWords: async (_root: string, text: string | null, _expiry: number, _submitted: number, _signal: AbortSignal, typed = true) => {
      vouched.push([text, typed]); return { observed: true }; } } as unknown as DaemonClient;
  let handlers: PtyViewHandlers | undefined;
  const views = { status: { kind: "ready", tmux: "tmux 3.8" }, recheck() {}, copy: async () => {}, paste: async () => "",
    open: (_at, _size, given) => { handlers = given; return { write: (d: string) => written.push(d), resize() {}, focus() {}, close() {} }; } } as PtyViews;
  const recovery = { resume: async () => {}, busy: false, notice: null, preflight: null, setPreflight() {}, attempt: 0 };
  const shown = render(<DaemonContext.Provider value={client}><PtyViewsProvider value={views}><ProviderSurface repo="/repo" root="sup1" agent={agent} alive sessionStatus="idle" recovery={recovery} /></PtyViewsProvider></DaemonContext.Provider>);
  await waitFor(() => expect(handlers).toBeTruthy());
  // A CLI agent's pane sits in the terminal's card.
  expect(shown.getByTestId("terminal-surface").contains(shown.getByTestId("provider-surface"))).toBe(true);
  const history = await shown.findByTestId("restart-history");
  expect(within(history).getByText("Keep my earlier request")).toBeTruthy();
  expect(within(history).getByRole("separator")).toBeTruthy();
  expect(within(history).queryByText("Only in the live terminal")).toBeNull();
  expect(within(history).queryByRole("textbox")).toBeNull();
  const term = xterms.at(-1)!;
  // What tmux 3.8 asks its client's terminal on every attach (captured from `tmux attach`), answered by xterm.js.
  const attach = "\x1b[?1049h\x1b[?2004h\x1b[?996n\x1b[c\x1b[>c\x1b[>q\x1b[?2026$p\x1b]10;?\x1b\\\x1b]11;?\x1b\\\x1b[18t\x1b[14t";
  await act(() => new Promise<void>((done) => { handlers!.onData(new TextEncoder().encode(attach)); term.write("", done); }));
  expect(written).toEqual(["\x1b[?1;2c", "\x1b[>0;276;0c", "\x1b[?2026;2$y", "\x1b]10;rgb:ffff/ffff/ffff\x1b\\", "\x1b]11;rgb:0000/0000/0000\x1b\\"]);
  // tmux took the terminal (its alternate screen): the client hears it once, for the engine's ready line.
  expect(attached).toEqual(["sup1"]);
  for (const key of "test it now\r") act(() => term.input(key, true));
  await waitFor(() => expect(written.at(-1)).toBe("\r"));
  // The gate is no wider: what's pasted is still not the person's typing (reported as not typed, no words).
  act(() => { term.paste("render it now"); term.input("\r", true); });
  await waitFor(() => expect(vouched).toEqual([["test it now", true], [null, false]]));
  shown.unmount();
  vi.unstubAllGlobals();
});

// A drawn agent opens on its live conversation, followed over the events socket; "Show raw" is its pane.
it("shows a native agent's live conversation, and its pane when asked for the raw view", async () => {
  const sockets: { url: string; onmessage: ((ev: { data: unknown }) => void) | null }[] = [];
  class FakeSocket {
    onopen: ((ev: unknown) => void) | null = null;
    onmessage: ((ev: { data: unknown }) => void) | null = null;
    onclose: ((ev: { code: number }) => void) | null = null;
    onerror: ((ev: unknown) => void) | null = null;
    constructor(readonly url: string) {
      sockets.push(this);
      queueMicrotask(() => this.onopen?.({}));
    }
    send() {
      this.onmessage?.({ data: JSON.stringify({ type: "agent_events", agent_id: "n1", events: WAITING, deltas: [] }) });
    }
    close() {}
  }
  vi.stubGlobal("WebSocket", FakeSocket);
  const agent = { id: "n1", provider: "native", surface: "native", status: "waiting", window: "s:@2", profile: "developer", route: "Ollama", local: true } as AgentDTO;
  const client = { token: "t", eventsUrl: (since: number, _repo?: string, follow?: { agent: string; since: number }) => `ws://d/v1/events?since=${since}&agent=${follow?.agent}&agent_since=${follow?.since}`,
    agent: async () => agent, meta: async () => ({ visuals: true }), answerNativePermission: async () => ({}), inboxAction: async () => ({}) } as unknown as DaemonClient;
  const recovery = { resume: async () => {}, busy: false, notice: null, preflight: null, setPreflight() {}, attempt: 0 };
  const surface = (raw: boolean) => <DaemonContext.Provider value={client}><ProviderSurface repo="/repo" root="n1" agent={agent} alive sessionStatus="idle" recovery={recovery} raw={raw} /></DaemonContext.Provider>;
  const shown = render(surface(false));
  expect(shown.getByTestId("provider-surface").dataset.card).toBe("native");
  // On the page itself, not in the terminal's card.
  expect(shown.queryByTestId("terminal-surface")).toBeNull();
  expect(sockets[0].url).toContain("agent=n1");
  // The followed events are drawn: the call waiting on the person is the permission card.
  expect((await shown.findByTestId("permission")).dataset.state).toBe("waiting");
  shown.rerender(surface(true));
  expect(shown.getByTestId("provider-surface").dataset.card).not.toBe("native");
  // The pane, like a CLI agent's, keeps the terminal's card.
  expect(shown.getByTestId("terminal-surface").contains(shown.getByTestId("provider-surface"))).toBe(true);
  shown.unmount();
  vi.unstubAllGlobals();
});

it("refreshes restart history on visible lifecycle changes", async () => {
  let hidden = false;
  const visibility = vi.spyOn(document, "hidden", "get").mockImplementation(() => hidden);
  try {
    const agent = { id: "sup1", provider: "claude", status: "idle", status_since: 1 } as AgentDTO;
    let served = agent;
    const transcript = vi.fn(async () => ({
      cursor: "history:1", reset: true,
      messages: [{ role: "user", text: "Earlier request", history: true }],
    }));
    const client = { transcript, agent: async () => served, meta: async () => ({ visuals: false }) } as unknown as DaemonClient;
    const recovery = { resume: async () => {}, busy: false, notice: null, preflight: null, setPreflight() {}, attempt: 0 };
    const surface = (row: AgentDTO, restarting = false) => (
      <DaemonContext.Provider value={client}>
        <ProviderSurface repo="/repo" root="sup1" agent={row} restarting={restarting} recovery={recovery} />
      </DaemonContext.Provider>
    );
    const shown = render(surface(agent));
    await shown.findByTestId("restart-history");
    await act(async () => shown.rerender(surface({ ...agent, tokens_total: 40 })));
    expect(transcript).toHaveBeenCalledTimes(1);
    await act(async () => {
      hidden = true;
      document.dispatchEvent(new Event("visibilitychange"));
    });
    await act(async () => shown.rerender(surface(agent, true)));
    expect(transcript).toHaveBeenCalledTimes(1);
    await act(async () => {
      hidden = false;
      document.dispatchEvent(new Event("visibilitychange"));
    });
    expect(transcript).toHaveBeenCalledTimes(2);
    await act(async () => shown.rerender(surface(agent)));
    expect(transcript).toHaveBeenCalledTimes(3);
    served = { ...agent, conversation: "resumed" };
    await act(async () => shown.rerender(surface(served)));
    expect(transcript).toHaveBeenCalledTimes(4);
  } finally {
    visibility.mockRestore();
  }
});

// Fresh palettes, both live switch directions and switching back on the same pane are covered by ThemeMatrix.

it("names a native agent's raw pane card by its model, as its header does", () => {
  const agent = { id: "sup1", provider: "native", surface: "native", status: "idle", model_display: "GPT‑5.4 Mini" } as AgentDTO;
  expect(surfaceCard(agent, true, null, null, null, "a browser tab can't show this pane")).toMatchObject({ kind: "failed", title: expect.stringContaining("GPT‑5.4 Mini") });
});

it("says why a session's CLI couldn't start, not that its credentials need attention", () => {
  const agent = { id: "sup1", provider: "claude", status: "failed", failed_why: "launch: claude isn't installed" } as AgentDTO;
  const card = surfaceCard(agent, undefined, "failed", null, null);
  expect(card).toMatchObject({ kind: "failed", why: "claude isn't installed" });
  expect(surfaceCard({ ...agent, failed_why: null }, undefined, "failed", null, null)).toMatchObject({ kind: "failed", why: expect.stringContaining("credentials") });
});
