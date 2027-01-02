import { act, cleanup, fireEvent, render, screen } from "@testing-library/react";
import { useState } from "react";
import { afterEach, expect, it, vi } from "vitest";
import { DaemonContext } from "../../api/context";
import { createAppStore } from "../../store/store";
import { FakeDaemon } from "../../test/fakeDaemon";
import { REPO, root } from "../../test/fixtures";
import { inTestStore } from "../../test/harness";
import { AgentMenu } from "./AgentMenu";
import { ProviderSurface } from "./ProviderSurface";
import { RestartHistory } from "./RestartHistory";

afterEach(cleanup);

it("opens the replacement session after confirming an available provider", async () => {
  const client = new FakeDaemon().client();
  vi.spyOn(client, "switchProviderTargets").mockResolvedValue({
    targets: [
      { provider: "opencode", workers: 2, installed: true, signed_in: true, percent_left: null, per_token: false, excluded: true, current: false, available: true },
      { provider: "codex", workers: 1, installed: true, signed_in: true, percent_left: 62, per_token: true, billing_revision: "paid-worker", current: false, available: true },
      { provider: "antigravity", workers: 3, installed: true, signed_in: true, percent_left: 0, per_token: true, current: false, available: false },
      { provider: "claude", workers: 0, installed: true, signed_in: true, percent_left: null, per_token: false, current: true, available: true },
    ],
    workers: 3,
  });
  vi.spyOn(client, "switchProvider").mockImplementation(async (id, provider, perToken, billingRevision) => {
    if (!perToken || billingRevision !== "paid-worker") throw new Error("Billing changed");
    return { root_id: `${id}-${provider}`, workers_moved: 1 };
  });
  const agent = root.agents![0];
  vi.spyOn(client, "transcript").mockImplementation(async (id) => ({
    messages: [], cursor: "0:0", reset: false,
    ...(id === `${agent.id}-codex` ? { provider_switch: { provider: "codex", workers_moved: 1 } } : {}),
  }));
  const recovery = { resume: async () => {}, busy: false, notice: null, preflight: null, setPreflight() {}, attempt: 0 };
  function Session() {
    const [selected, select] = useState(agent.id);
    return selected === agent.id
      ? <AgentMenu client={client} root={agent.id} agent={agent} workspace={root} repo={REPO} refresh={async () => {}} onSession={select}
          closeSession={{ label: "Close session", close() {} }} />
      : <DaemonContext.Provider value={client}>
          <ProviderSurface repo={REPO} root={selected} agent={{ ...agent, id: selected, provider: "codex" }} recovery={recovery} />
        </DaemonContext.Provider>;
  }
  render(inTestStore(<Session />, createAppStore()));
  fireEvent.click(screen.getByRole("button", { name: "More actions" }));
  await act(async () => { fireEvent.click(screen.getByRole("menuitem", { name: /switch provider/i })); });
  // The form fixes the menu's width, so a label that can't wrap would overflow it.
  expect(screen.getByTestId("close-session").classList.contains("whitespace-nowrap")).toBe(false);
  const codex = screen.getByRole("radio", { name: /codex/i });
  expect((screen.getByRole("button", { name: /^switch$/i }) as HTMLButtonElement).disabled).toBe(true);
  fireEvent.click(codex);
  expect(screen.getByText(/\b1 worker\b/)).toBeTruthy();
  expect((screen.getByRole("radio", { name: /gemini/i }) as HTMLInputElement).disabled).toBe(true);
  expect((screen.getByRole("radio", { name: /claude/i }) as HTMLInputElement).disabled).toBe(true);
  await act(async () => { fireEvent.click(screen.getByRole("button", { name: /^switch$/i })); });
  expect(screen.getByTestId("provider-switched")).toBeTruthy();
});

it("shows a switch receipt that completes without a status change", async () => {
  const client = new FakeDaemon().client();
  const agent = { ...root.agents![0], provider: "codex" };
  const calls = vi.spyOn(client, "transcript").mockResolvedValue({
    messages: [], cursor: "0:0", reset: false,
  });
  const recovery = { resume: async () => {}, busy: false, notice: null, preflight: null, setPreflight() {}, attempt: 0 };
  const surface = (done: boolean) => (
    <DaemonContext.Provider value={client}>
      <ProviderSurface repo={REPO} root={agent.id} agent={{ ...agent, provider_switch_done: done }} recovery={recovery} />
    </DaemonContext.Provider>
  );
  const shown = render(surface(false));
  await act(async () => {});
  expect(screen.queryByTestId("provider-switched")).toBeNull();
  calls.mockResolvedValue({ messages: [], cursor: "0:0", reset: false,
    provider_switch: { provider: "codex", workers_moved: 1 } });
  await act(async () => shown.rerender(surface(true)));
  expect(screen.getByTestId("provider-switched")).toBeTruthy();
});

it("recovers from a transient transcript request failure while visible", async () => {
  vi.useFakeTimers();
  try {
    const client = new FakeDaemon().client();
    vi.spyOn(client, "transcript").mockRejectedValueOnce(new Error("Disconnected")).mockResolvedValue({
      messages: [{ role: "user", text: "Earlier request", history: true }], cursor: "history:1", reset: false,
    });
    await act(async () => {
      render(<DaemonContext.Provider value={client}><RestartHistory id="same" revision="same" showHistory /></DaemonContext.Provider>);
    });
    expect(screen.getByRole("status")).toBeTruthy();
    await act(async () => { await vi.runOnlyPendingTimersAsync(); });
    expect(screen.queryByRole("status")).toBeNull();
    expect(screen.getByText("Earlier request")).toBeTruthy();
  } finally {
    vi.useRealTimers();
  }
});

it("keeps the switch form and action dialog within the session pane on narrow windows", async () => {
  const client = new FakeDaemon().client();
  vi.spyOn(client, "switchProviderTargets").mockResolvedValue({
    targets: [{ provider: "codex", workers: 0, installed: true, signed_in: true, percent_left: 62, per_token: false, current: false, available: true }],
    workers: 0,
  });
  const agent = root.agents![0];
  vi.stubGlobal("innerWidth", 720);
  vi.stubGlobal("innerHeight", 480);
  try {
    render(inTestStore(
      <header>
        <AgentMenu client={client} root={agent.id} agent={agent} workspace={root} repo={REPO} refresh={async () => {}}
          closeSession={{ label: "Close session", close() {} }} />
      </header>,
      createAppStore(),
    ));
    const trigger = screen.getByRole("button", { name: "More actions" });
    vi.spyOn(screen.getByRole("banner"), "getBoundingClientRect").mockReturnValue(new DOMRect(352, 40, 368, 80));
    const expectInsidePane = ({ style }: HTMLElement) => {
      expect(style.position).toBe("fixed");
      const right = window.innerWidth - Number.parseFloat(style.right);
      const width = Number.parseFloat(style.maxWidth);
      expect(width).toBeGreaterThan(0);
      expect(right).toBeLessThanOrEqual(720);
      expect(right - width).toBeGreaterThanOrEqual(352);
      const top = Number.parseFloat(style.top);
      const height = Number.parseFloat(style.maxHeight);
      expect(height).toBeGreaterThan(0);
      expect(top).toBeGreaterThanOrEqual(120);
      expect(top + height).toBeLessThanOrEqual(480);
      expect(style.overflowY).toBe("auto");
    };
    fireEvent.click(trigger);
    await act(async () => { fireEvent.click(screen.getByRole("menuitem", { name: /switch provider/i })); });

    const menu = screen.getByRole("menu");
    expectInsidePane(menu);

    vi.stubGlobal("innerWidth", 820);
    fireEvent(window, new Event("resize"));
    expect(menu.style.position).toBe("");
    expect(menu.style.maxHeight).toBe("");
    expect(screen.getByRole("button", { name: /^switch$/i })).toBeTruthy();

    vi.stubGlobal("innerWidth", 720);
    fireEvent(window, new Event("resize"));
    fireEvent.click(screen.getByRole("menuitem", { name: /hand over/i }));
    expectInsidePane(screen.getByRole("dialog"));
    fireEvent.click(screen.getByRole("button", { name: "Cancel" }));
    fireEvent.click(trigger);
    expect(screen.getByTestId("close-session").classList.contains("whitespace-nowrap")).toBe(false);
  } finally {
    vi.unstubAllGlobals();
  }
});

it("keeps the blocking agent visible when refreshing a paused session fails", async () => {
  const client = new FakeDaemon().client();
  const blocker = "external-agent-42";
  vi.spyOn(client, "switchProviderTargets").mockResolvedValueOnce({
    targets: [{ provider: "codex", workers: 0, installed: true, signed_in: true, percent_left: 62, per_token: false, current: false, available: true }],
    workers: 0,
  }).mockRejectedValueOnce(new Error("Session paused"));
  vi.spyOn(client, "switchProvider").mockRejectedValueOnce(new Error(`Still running: ${blocker}`));
  const agent = root.agents![0];
  render(inTestStore(
    <AgentMenu client={client} root={agent.id} agent={agent} workspace={root} repo={REPO} refresh={async () => {}} onSession={() => {}} />,
    createAppStore(),
  ));
  fireEvent.click(screen.getByRole("button", { name: "More actions" }));
  await act(async () => { fireEvent.click(screen.getByRole("menuitem", { name: /switch provider/i })); });
  await act(async () => { fireEvent.click(screen.getByRole("button", { name: /^switch$/i })); });
  expect(screen.getByRole("alert").textContent).toContain(blocker);
});

it.each([
  ["opens the successor once when the same root leaves the feed", true],
  ["keeps the newly selected session when an earlier switch finishes", false],
])("%s", async (_name, gone) => {
  const client = new FakeDaemon().client();
  vi.spyOn(client, "switchProviderTargets").mockResolvedValue({
    targets: [{ provider: "codex", workers: 0, installed: true, signed_in: true, percent_left: 62, per_token: false, current: false, available: true }],
    workers: 0,
  });
  let complete!: (result: Awaited<ReturnType<typeof client.switchProvider>>) => void;
  vi.spyOn(client, "switchProvider").mockImplementation(() => new Promise((resolve) => { complete = resolve; }));
  const agent = root.agents![0];
  const store = createAppStore();
  const opened: string[] = [];
  const menu = (id: string, missing = false) => inTestStore(
    <AgentMenu client={client} root={id} agent={{ ...agent, id }} workspace={root} repo={REPO} refresh={async () => {}} gone={missing} onSession={(next) => opened.push(next)} />,
    store,
  );
  const { rerender } = render(menu(agent.id));
  fireEvent.click(screen.getByRole("button", { name: "More actions" }));
  await act(async () => { fireEvent.click(screen.getByRole("menuitem", { name: /switch provider/i })); });
  fireEvent.click(screen.getByRole("button", { name: /^switch$/i }));
  rerender(gone ? menu(agent.id, true) : menu("different-session"));
  const successor = "old-session-successor";
  await act(async () => complete({ root_id: successor, workers_moved: 0 }));

  expect(opened).toEqual(gone ? [successor] : []);
  if (!gone) {
    fireEvent.click(screen.getByRole("button", { name: "More actions" }));
    expect((screen.getByRole("menuitem", { name: /switch provider/i }) as HTMLButtonElement).disabled).toBe(false);
  }
});
