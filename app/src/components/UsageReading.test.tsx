import { connectDaemon, renderApp, inTestContext } from "../test/harness";
import { act, cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import App from "../App";
import { ONBOARDED_KEY } from "../api/providers";
import { DaemonClient, type Usage } from "../api/client";
import type { Forecast, SessionDTO } from "../api/schema";
import { when } from "../screens/Account/usage";
import { UsageContext, UsageProvider, useUsage } from "../store/usage";
import { BASE_URL, FakeDaemon, TOKEN, freshProviders, type DaemonData } from "../test/fakeDaemon";
import { REPO, root } from "../test/fixtures";
import { DESIGN_NOW, usageScenario, type UsageScenario } from "../test/usage";
import { SessionUsage } from "./SessionHeader/SessionUsage";
import { Sidebar } from "./Sidebar";

vi.mock("./PtyTerminal", () => import("../test/panes"));

const session: SessionDTO = { id: "sup1", workspace_id: "proj", profile: "supervisor", status: "idle", mode: "interactive", created_at: 0, goal: "Ship ls --json" };

beforeEach(() => {
  localStorage.clear();
  localStorage.setItem(ONBOARDED_KEY, "1");
  // The design's clock, so the readings say what it says; timers stay real.
  vi.useFakeTimers({ toFake: ["Date"] });
  vi.setSystemTime(DESIGN_NOW);
});
afterEach(() => {
  cleanup();
  vi.useRealTimers();
});

function app(scenario: UsageScenario, data: Partial<DaemonData> = {}) {
  const daemon = new FakeDaemon({ repos: [{ repo_root: REPO, name: "proj" }], sessions: [session], workspaces: [root], usage: usageScenario(scenario), ...data });
  const { client, store, sync } = connectDaemon(daemon);
  renderApp(<App store={store} client={client} refresh={sync.refresh} />);
  return { daemon, stop: () => sync.stop() };
}

const foot = () => screen.getByTestId("sidebar-foot");
const usageAsked = (daemon: FakeDaemon) => daemon.requests.filter((r) => r.method === "GET" && r.path === "/usage").length;
/* The header's reading; it is not there while it has nothing to say. */
const bar = () => screen.queryByTestId("session-usage");
const state = () => bar()?.dataset.state ?? "none";
const loadedReading = () =>
  waitFor(() => {
    const reading = screen.getByTestId("session-usage");
    expect(reading.dataset.state).toBe("reading");
    return reading;
  });
/* The tooltip's lines, one per provider. */
const rows = () => screen.getAllByTestId("usage-provider");
const row = (provider: string) => rows().find((p) => p.dataset.provider === provider);

/* Says when the usage read has come back, either way: only then does "nothing shown" mean anything. */
function Settled() {
  const { usage, error } = useUsage();
  return usage || error != null ? <i data-testid="usage-settled" /> : null;
}

/* The agent on screen: its provider, or the whole of it; null while none is shown. */
type Shown = string | { provider: string; route: string } | null;

/* The header's reading alone, for that agent. */
function reader(daemon: FakeDaemon, agent: Shown, { pollMs = 60_000, client: daemonClient = daemon.client(), sessionProvider, root: sessionRoot }: {
  pollMs?: number; client?: DaemonClient; sessionProvider?: string; root?: string;
} = {}) {
  const { client, store, sync } = connectDaemon(daemon, daemonClient);
  store.dispatch({ type: "account", account: daemon.data.account });
  const open = vi.fn();
  const tree = (of: Shown, root = sessionRoot) => inTestContext(<><UsageProvider client={client} pollMs={pollMs}>
          <SessionUsage repo={REPO} root={root} agent={typeof of === "string" ? { provider: of } : of} sessionProvider={sessionProvider} onOpen={open} />
          <Settled />
        </UsageProvider></>, { client, store }, { daemon: true, sessions: true, providers: true });
  const view = render(tree(agent));
  return { open, show: (of: Shown, root?: string) => view.rerender(tree(of, root)), stop: () => sync.stop() };
}
const reading = (data: Partial<DaemonData>, agent: Shown = "claude", fetch?: (daemon: FakeDaemon) => typeof globalThis.fetch, sessionProvider?: string) => {
  const daemon = new FakeDaemon({ repos: [{ repo_root: REPO, name: "proj" }], ...data });
  return { daemon, ...reader(daemon, agent, { client: fetch ? new DaemonClient({ baseUrl: BASE_URL, token: TOKEN, fetch: fetch(daemon) }) : undefined, sessionProvider }) };
};

/* A provider's forecast as GET /routing carries it; a run-out time gives it one window that runs out. */
const forecastOf = (provider: string, state: Forecast["state"], exhausts_at: number | null = null): Forecast => ({
  provider, state, model: null, next_expiry: null, governing_window: exhausts_at ? "weekly" : null,
  windows: exhausts_at ? [{ scope: "weekly", used: 84, observed_at: Date.now() / 1000, confident: true, exhausts_at, projected_percent: 120, remaining_per_day: null, resets_at: null, reason: null }] : [],
});
const unknownReading = (provider: string) => ({ provider, known: false, limited: false, limited_until: null, updated_at: null, windows: [] });
/* Claude reporting its 5-hour window alone, that full. */
const fiveHourOnly = (used: number): Usage => {
  const usage = usageScenario("normal");
  return { ...usage, providers: usage.providers.map((p) => (p.provider === "claude" ? { ...p, windows: p.windows.filter((w) => w.minutes === 300).map((w) => ({ ...w, used })) } : p)) };
};

describe("the open session's usage reading", () => {
  it("refreshes forecasts when the usage reading changes", async () => {
    const daemon = new FakeDaemon({ repos: [{ repo_root: REPO, name: "proj" }] });
    const { client, store, sync } = connectDaemon(daemon);
    const answers: ((routing: Awaited<ReturnType<typeof client.routing>>) => void)[] = [];
    const idle = await client.routing(REPO, { learned: false });
    vi.spyOn(client, "routing").mockImplementation(() => new Promise((resolve) => { answers.push(resolve); }));
    const tree = (usage: Usage) => inTestContext(
      <UsageContext.Provider value={{ usage, saved: [], checking: false, error: null, reload: async () => {} }}>
        <SessionUsage repo={REPO} agent={{ provider: "claude" }} onOpen={() => {}} />
      </UsageContext.Provider>, { client, store }, { daemon: true, sessions: true, providers: true },
    );
    const initial = usageScenario("normal");
    const view = render(tree(initial));
    expect(answers).toHaveLength(1);
    const same = structuredClone(initial);
    for (const provider of same.providers) {
      if (provider.provider === "codex") provider.updated_at = Date.now() / 1000 + 60;
    }
    await act(async () => { view.rerender(tree(same)); });
    expect(answers).toHaveLength(1);
    const changed = structuredClone(initial);
    changed.providers.find((p) => p.provider === "claude")!.updated_at = Date.now() / 1000 + 60;
    await act(async () => { view.rerender(tree(changed)); });
    expect(answers).toHaveLength(2);
    await act(async () => { answers[1]({ ...idle, forecast: [forecastOf("claude", "shortfall")], saving: ["claude"] }); });
    expect(bar()?.dataset.tone).toBe("warn");
    // The answer for the earlier reading comes last, and is dropped.
    await act(async () => { answers[0]({ ...idle, forecast: [forecastOf("claude", "unknown")], saving: [] }); });
    expect(bar()?.dataset.tone).toBe("warn");
    sync.stop();
  });

  it("refreshes an expired forecast on an equivalent usage poll", async () => {
    const expiry = Date.now() / 1000 + 30;
    const daemon = new FakeDaemon({ routingForecast: [
      { ...forecastOf("claude", "shortfall"), next_expiry: expiry },
    ], routingSaving: ["claude"] });
    const { client, store, sync } = connectDaemon(daemon);
    const usage = usageScenario("normal");
    const tree = () => inTestContext(
      <UsageContext.Provider value={{ usage: structuredClone(usage), saved: [], checking: false, error: null, reload: async () => {} }}>
        <SessionUsage repo={REPO} agent={{ provider: "claude" }} onOpen={() => {}} />
      </UsageContext.Provider>, { client, store }, { daemon: true, sessions: true, providers: true },
    );
    const view = render(tree());
    await waitFor(() => expect(bar()?.dataset.tone).toBe("warn"));
    daemon.data.routingForecast = [forecastOf("claude", "unknown")];
    daemon.data.routingSaving = [];
    vi.setSystemTime((expiry + 1) * 1000);
    await act(async () => { view.rerender(tree()); });
    expect(bar()?.dataset.tone).not.toBe("warn");
    sync.stop();
  });

  it("refreshes on an equivalent usage poll after a forecast read that never finished", async () => {
    const daemon = new FakeDaemon({ routingForecast: [forecastOf("claude", "shortfall")], routingSaving: ["claude"] });
    const { client, store, sync } = connectDaemon(daemon);
    vi.spyOn(client, "routing").mockReturnValueOnce(new Promise(() => {}));
    const usage = usageScenario("normal");
    const tree = () => inTestContext(
      <UsageContext.Provider value={{ usage: structuredClone(usage), saved: [], checking: false, error: null, reload: async () => {} }}>
        <SessionUsage repo={REPO} agent={{ provider: "claude" }} onOpen={() => {}} />
      </UsageContext.Provider>, { client, store }, { daemon: true, sessions: true, providers: true },
    );
    vi.useFakeTimers();
    try {
      const view = render(tree());
      await act(async () => { await vi.advanceTimersByTimeAsync(30_000); });
      await act(async () => { view.rerender(tree()); });
      await act(async () => { await vi.advanceTimersByTimeAsync(1_000); });
      expect(bar()?.dataset.tone).toBe("warn");
    } finally {
      vi.useRealTimers();
      sync.stop();
    }
  });

  it.each(["normal", "several"] as const)("the header shows usage and warnings, the foot's pill opens Account, and theme choices live in Settings (%s)", async (scenario) => {
    const { daemon } = app(scenario, { account: { signed_in: true, name: "Alex Rivera", plan: "pro" }, providers: freshProviders({ antigravity: { path: "/bin/agy", version: "1" } }) });
    await waitFor(() => expect(usageAsked(daemon)).toBeGreaterThan(0));
    await waitFor(() => expect(screen.getByTestId("sidebar-foot-row")).toBeTruthy());
    const reading = await loadedReading();
    expect(reading.dataset.provider).toBe("claude");
    expect(reading.dataset.tone).toBe(scenario === "normal" ? "ok" : "warn");
    expect(rows().map((p) => p.dataset.provider)).toEqual(scenario === "several" ? ["claude", "antigravity"] : ["claude", "codex"]);
    expect(screen.getByTestId("usage-tip").textContent).toContain(scenario === "normal" ? "9%" : "63%");
    // The foot carries no reading of its own.
    expect(foot().contains(reading)).toBe(false);
    expect(screen.queryByRole("group", { name: "Theme" })).toBeNull();
    const account = screen.getByRole("button", { name: /^Open Account Usage/ });
    await waitFor(() => expect(account.firstElementChild!.textContent).toBe("AR"));
    fireEvent.click(account);
    expect(screen.getByRole("tab", { name: "Usage" }).getAttribute("aria-selected")).toBe("true");
    fireEvent.click(screen.getByRole("tab", { name: "Account" }));
    expect(await screen.findByRole("region", { name: "Account" })).toBeTruthy();
    expect(screen.queryByRole("dialog")).toBeNull();
    // Signing out returns to the sign-in gate: nothing else, the sidebar gone.
    fireEvent.click(await screen.findByRole("button", { name: "Sign out" }));
    await screen.findByTestId("signin-gate");
    expect(screen.queryByRole("complementary", { name: "Sidebar" })).toBeNull();
    // Signed in again (another account): back in the app, its initials in the sidebar.
    daemon.deferLogin = true;
    daemon.data.accountAfterLogin = { signed_in: true, name: "Sam Rivera", plan: "pro" };
    fireEvent.click(screen.getByRole("button", { name: "Sign in with your browser" }));
    await screen.findByText("Waiting for the browser…");
    daemon.completeLogin();
    await waitFor(() => expect(screen.getByRole("button", { name: /^Open Account Usage/ }).firstElementChild!.textContent).toBe("SR"));
    // Settings opens from the profile, and from the foot's gear.
    expect(within(screen.getByTestId("sidebar-foot-row")).getByRole("button", { name: "Settings" })).toBeTruthy();
    fireEvent.click(screen.getByRole("button", { name: /^Open Account Usage/ }));
    fireEvent.click(await screen.findByRole("tab", { name: "General" }));
    const settings = await screen.findByRole("region", { name: "Settings" });
    const theme = within(settings).getByRole("group", { name: "Theme" });
    fireEvent.click(within(theme).getByRole("button", { name: "Dark" }));
    expect(document.documentElement.dataset.theme).toBe("dark");
    fireEvent.click(within(theme).getByRole("button", { name: "Light" }));
    expect(document.documentElement.dataset.theme).toBe("light");
    fireEvent.click(within(theme).getByRole("button", { name: "System" }));
    expect(document.documentElement.dataset.theme).toBeUndefined();
    expect(within(screen.getByRole("complementary", { name: "Sidebar" })).queryByRole("group", { name: "Theme" })).toBeNull();
    // The walkthrough has no button in the foot any more.
    expect(screen.queryByRole("button", { name: "Show the walkthrough" })).toBeNull();
    expect(within(foot()).queryByTestId("connection")).toBeNull();
    // The footer stays on one row.
    const pages = screen.getByTestId("sidebar-foot-row");
    expect(pages.className).toContain("whitespace-nowrap");
    expect(within(pages).getByRole("button", { name: /^Open Account Usage/ }).querySelector("button")).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: /^Open Account Usage/ }));
    fireEvent.click(screen.getByRole("tab", { name: "Account" }));
    await screen.findByTestId("plan");
  });

  it("near a limit the header warns for the session's provider and opens Account › Usage", async () => {
    const scrolled = vi.fn();
    Element.prototype.scrollIntoView = scrolled;
    app("near");
    const reading = await loadedReading();
    expect(reading.dataset.provider).toBe("claude");
    expect(screen.getByTestId("usage-tip").textContent).toContain("63%");
    expect(reading.dataset.tone).toBe("warn");
    expect(screen.getByTestId("session-bar").contains(reading)).toBe(true);

    fireEvent.click(reading);
    // The click opens the usage menu; its last item goes on to Account › Usage.
    fireEvent.click(screen.getByTestId("usage-details"));
    const usage = await screen.findByTestId("usage");
    expect(screen.getByRole("tab", { name: "Usage" }).getAttribute("aria-selected")).toBe("true");
    await waitFor(() => expect(scrolled.mock.contexts).toContain(usage));
    // Near means 97% (provider_health.CLOSING_PERCENT).
    expect(within(usage).getByRole("article", { name: "Claude" }).getAttribute("data-state")).toBe("warn");
    // Asked again from the foot with Account already open, it scrolls back to Usage.
    const before = scrolled.mock.calls.length;
    fireEvent.click(screen.getByRole("button", { name: /^Open Account Usage/ }));
    await waitFor(() => expect(scrolled.mock.calls.length).toBe(before + 1));
    expect(scrolled.mock.contexts.at(-1)).toBe(usage);
  });

  it("follows the provider of the agent on screen, without repeating its model", async () => {
    const { stop } = app("normal", { workspaces: [{ ...root, agents: root.agents?.map((a) => ({ ...a, model: "claude-opus-4-7" })) }] });
    // The reading follows the session's provider (Claude 9%), rather than the fuller Codex (41%).
    await waitFor(() => expect(bar()?.dataset.provider).toBe("claude"));
    expect(screen.queryByTestId("usage-model")).toBeNull();
    expect(screen.getByTestId("usage-tip").textContent).toContain("9%");
    stop();
    cleanup();

    // Another agent moves the reading. Antigravity is limited with no weekly window: the limit is said, in red.
    const { show } = reading({ usage: usageScenario("several"), providers: freshProviders({ antigravity: { path: "/bin/agy", version: "1" } }) });
    await waitFor(() => expect(bar()?.dataset.provider).toBe("claude"));
    expect(screen.getByTestId("usage-tip").textContent).toContain("63%");
    show("antigravity");
    await waitFor(() => expect(bar()?.dataset.provider).toBe("antigravity"));
    expect(state()).toBe("reading");
    expect(bar()!.dataset.tone).toBe("limit");
    expect(bar()!.className).toContain("text-fail");
  });

  it("shows both providers' plan details on hover and keyboard focus", async () => {
    const now = Date.now() / 1000;
    const usage = usageScenario("normal");
    const { open } = reading({
      usage,
      routingForecast: [forecastOf("claude", "shortfall", now + 86400), forecastOf("codex", "shortfall", now + 2 * 86400)],
      routingSaving: ["claude", "codex"],
    });
    await waitFor(() => expect(rows().map((p) => p.dataset.state)).toEqual(["warn", "warn"]));
    const trigger = bar()!;
    expect(screen.queryByRole("tooltip")).toBeNull();
    fireEvent.mouseEnter(trigger);
    let tip = screen.getByRole("tooltip");
    expect(trigger.getAttribute("aria-describedby")).toBe(tip.id);
    expect(rows().map((p) => p.dataset.provider)).toEqual(["claude", "codex"]);
    const details = tip.textContent;
    for (const [provider, name, percent, days] of [["claude", "Claude", 9, 1], ["codex", "Codex", 41, 2]] as const) {
      const week = usage.providers.find((p) => p.provider === provider)!.windows.find((w) => w.name === "weekly")!;
      expect(row(provider)?.textContent).toContain(name);
      expect(row(provider)?.textContent).toContain(`${percent}%`);
      expect(row(provider)?.textContent).toContain(when(now + days * 86400, now));
      expect(row(provider)?.textContent).toContain(when(week.resets_at!, now));
    }
    fireEvent.mouseLeave(trigger);
    expect(screen.queryByRole("tooltip")).toBeNull();
    act(() => trigger.focus());
    tip = screen.getByRole("tooltip");
    expect(tip.textContent).toBe(details);
    act(() => trigger.blur());
    expect(screen.queryByRole("tooltip")).toBeNull();
    fireEvent.click(trigger);
    expect(open).toHaveBeenCalledTimes(1);
  });

  it("shows a second provider running short ahead of a fuller, healthy plan", async () => {
    const usage = usageScenario("normal");
    const codex = usage.providers.find((provider) => provider.provider === "codex")!;
    usage.providers.push({ ...codex, provider: "antigravity", windows: codex.windows.map((window) => ({ ...window, used: 10 })) });
    reading({
      usage,
      routingForecast: [forecastOf("antigravity", "shortfall"), forecastOf("codex", "on_track")],
      routingSaving: ["antigravity"],
    });
    await loadedReading();
    const second = await screen.findByTestId("usage-second");
    expect(second.dataset.provider).toBe("antigravity");
    expect(second.dataset.state).toBe("warn");
    expect(rows().map((p) => p.dataset.provider)).toEqual(["claude", "codex"]);
  });

  it.each([
    ["on_track", [], "ok"],
    ["shortfall", [], "ok"],
    ["shortfall", ["claude"], "warn"],
    ["limited", [], "limit"],
    ["unknown", [], "unknown"],
  ] as const)("reads a %s forecast, the daemon saving %j, as %s", async (forecast, saving, status) => {
    reading({ usage: usageScenario("normal"), routingForecast: [forecastOf("claude", forecast)], routingSaving: [...saving] });
    await waitFor(() => expect(row("claude")?.dataset.state).toBe(status));
  });

  it("Antigravity's reading is its fullest grouped weekly window, named in full in the reading's label", async () => {
    const now = Date.now() / 1000;
    const usage = usageScenario("normal");
    const weekly = (name: string, used: number) => ({ used, resets_at: now + 86400, minutes: 10080, name, short: name });
    const agy = { provider: "antigravity", known: true, limited: false, limited_until: null, updated_at: now, windows: [weekly("Claude weekly", 12), weekly("Gemini weekly", 26)] };
    reading({ usage: { ...usage, providers: usage.providers.map((p) => (p.provider === "antigravity" ? agy : p)) }, routingForecast: [forecastOf("antigravity", "on_track")] }, "antigravity");
    await waitFor(() => expect(row("antigravity")?.dataset.state).toBe("ok"));
    expect((screen.getByTestId("usage-meter").firstElementChild as HTMLElement).style.width).toBe("26%");
  });

  it.each([
    ["no agent is shown", () => usageScenario("near"), null],
    ["it runs a model on this machine", () => usageScenario("near"), "native"],
    ["it runs on OpenCode", () => usageScenario("near"), "opencode"],
  ] as const)("says nothing while %s", async (_, usage, agent) => {
    reading({ usage: usage(), providers: freshProviders({ claude: { path: "/bin/claude", version: "2" } }) }, agent);
    await screen.findByTestId("usage-settled");
    expect(bar()).toBeNull();
  });

  it.each([
    ["no reported usage", (): Usage => ({ providers: [unknownReading("claude"), unknownReading("codex")], near: [] }), "claude"],
    ["no weekly window", () => fiveHourOnly(36), "claude"],
    ["an API-key route", () => usageScenario("near"), { provider: "claude", route: "Anthropic API" }],
    ["a local worker under a subscription supervisor", () => usageScenario("near"), "native"],
  ] as const)("keeps the session's usage card with %s without an inline reading", async (_, usage, agent) => {
    reading({
      usage: usage(),
      providers: freshProviders({ claude: { path: "/bin/claude", version: "2" }, codex: { path: "/bin/codex", version: "1" } }),
    }, agent, undefined, "claude");
    await waitFor(() => expect(state()).toBe("details"));
    expect(screen.queryByTestId("usage-meter")).toBeNull();
    expect(rows().map((p) => p.dataset.provider)).toEqual(["claude", "codex"]);
  });

  it("near a limit in a window other than the weekly one, still warns", async () => {
    reading({ usage: fiveHourOnly(98) });
    await waitFor(() => expect(state()).toBe("reading"));
    expect(bar()!.dataset.provider).toBe("claude");
    expect(bar()!.dataset.tone).toBe("warn");
  });

  it.each([
    ["filling", "5-hour", 98, false],
    ["at its limit", "5-hour", 100, true],
    ["high for the week", "weekly", 88, false],
  ] as const)("a window %s: the hover says when it resets, the header doesn't", async (_, name, used, limited) => {
    const usage = usageScenario("normal");
    const claude = usage.providers.find((p) => p.provider === "claude")!;
    const window = claude.windows.find((w) => w.name === name)!;
    window.used = used;
    if (limited) Object.assign(claude, { limited: true, limited_until: window.resets_at });
    reading({ usage });
    await loadedReading();
    const reset = when(window.resets_at!, Date.now() / 1000);
    await waitFor(() => expect(row("claude")?.textContent).toContain(reset));
    expect(bar()!.firstElementChild!.nextElementSibling!.textContent).not.toContain(reset);
    if (name === "5-hour") {
      expect(row("claude")?.textContent).toContain(`5-hour limit resets ${reset}`);
      expect(bar()!.getAttribute("aria-label")).not.toContain(reset);
    }
  });

  it("the hover counts the session's tokens, never another session's late answer", async () => {
    const daemon = new FakeDaemon({
      repos: [{ repo_root: REPO, name: "proj" }], sessions: [session, { ...session, id: "sup2" }], workspaces: [root, { ...root, id: "two", agents: root.agents?.map((a) => ({ ...a, id: "sup2" })) }],
      usage: usageScenario("normal"), sessionTokens: { sup1: 12_400_000 },
    });
    const client = daemon.client();
    const read = vi.spyOn(client, "sessionTokens");
    const { show } = reader(daemon, "claude", { client, root: "sup1" });
    await loadedReading();
    expect(read).not.toHaveBeenCalled();
    fireEvent.mouseEnter(bar()!);
    expect((await screen.findByTestId("usage-tokens")).textContent).toContain("12.4M");

    // An engine that sends no count: no line, and the first session's is not left up.
    show("claude", "sup2");
    expect(screen.queryByTestId("usage-tokens")).toBeNull();
    fireEvent.mouseLeave(bar()!);
    let answer!: (tokens: number) => void;
    read.mockReturnValueOnce(new Promise<number>((resolve) => { answer = resolve; }));
    show("claude", "sup1");
    fireEvent.mouseEnter(bar()!);
    show("claude", "sup2");
    await act(async () => answer(999));
    expect(screen.queryByTestId("usage-tokens")).toBeNull();
  });

  it("a confirmed limit is shown in red, ahead of a fuller reading, over a forecast that says otherwise, with its reset", async () => {
    reading({ usage: usageScenario("several"), providers: freshProviders({ antigravity: { path: "/bin/agy", version: "1" } }), routingForecast: [forecastOf("antigravity", "on_track"), forecastOf("codex", "shortfall", Date.now() / 1000 + 86400)], routingSaving: ["codex"] }, "codex");
    // Codex's forecast arriving means the forecasts are read, so a red that is only the pre-forecast state shows here.
    await waitFor(() => expect(row("codex")?.dataset.state).toBe("warn"));
    expect(row("antigravity")?.dataset.state).toBe("limit");
    const reset = usageScenario("several").providers.find((p) => p.provider === "antigravity")!.limited_until!;
    expect(row("antigravity")?.textContent).toContain(when(reset, Date.now() / 1000));
    // The second provider is at its limit, so the header names it beside the agent's own.
    expect(screen.getByTestId("usage-second").dataset.provider).toBe("antigravity");
    expect(screen.getByTestId("usage-second").dataset.state).toBe("limit");
  });

  it("the run-out comes from the governing window, not an earlier non-binding one", async () => {
    const now = Date.now() / 1000;
    const window = (scope: string, exhausts_at: number) => ({ scope, used: 84, observed_at: now, confident: true, exhausts_at, projected_percent: 120, remaining_per_day: null, resets_at: null, reason: null });
    const forecast: Forecast = { provider: "claude", state: "shortfall", model: null, next_expiry: null, governing_window: "weekly", windows: [window("5h", now + 3600), window("weekly", now + 86400)] };
    reading({ usage: usageScenario("normal"), routingForecast: [forecast], routingSaving: ["claude"] });
    await waitFor(() => expect(row("claude")?.dataset.state).toBe("warn"));
    const tip = screen.getByTestId("usage-tip").textContent ?? "";
    expect(tip).toContain(when(now + 86400, now));
    expect(tip).not.toContain(when(now + 3600, now));
  });

  it("a failed forecast read makes the provider's status neutral again", async () => {
    let fail = false;
    reading({ usage: usageScenario("normal"), routingForecast: [forecastOf("claude", "shortfall", Date.now() / 1000 + 86400)], routingSaving: ["claude"] }, "claude", (daemon) => (input, init) =>
      fail && new URL(String(input)).pathname.endsWith("/routing") ? Promise.resolve(new Response("{}", { status: 500 })) : daemon.fetch(input, init));
    await waitFor(() => expect(row("claude")?.dataset.state).toBe("warn"));
    fail = true;
    fireEvent.focus(window);
    await waitFor(() => expect(row("claude")?.dataset.state).toBe("unknown"));
  });

  it("shows a pending first read, then clears it when no usage is reported", async () => {
    reading({ usage: { providers: [], near: [] } });
    expect(state()).toBe("checking");
    await screen.findByTestId("usage-settled");
    expect(state()).toBe("none");
  });

  it("suppresses a signed-out provider's stale plan reading", async () => {
    reading({
      usage: usageScenario("near"),
      providers: freshProviders({ claude: { path: "/bin/claude", version: "2", signed_in: false } }),
    });
    await screen.findByTestId("usage-settled");
    await act(async () => {});
    expect(bar()).toBeNull();
  });

  it.each([
    ["claude", "failed"],
    // A model on this machine has no plan to read: a failed read says nothing about it.
    ["native", "none"],
  ])("when the load really failed, an agent on %s reads %s", async (provider, shown) => {
    reading({}, provider, (daemon) => (input, init) =>
      new URL(String(input)).pathname.endsWith("/usage") ? Promise.resolve(new Response("{}", { status: 500 })) : daemon.fetch(input, init));
    await screen.findByTestId("usage-settled");
    await waitFor(() => expect(state()).toBe(shown));
  });
});

describe("the usage feed", () => {
  it("shows the saved weekly reading during launch and wake refreshes", async () => {
    const account = { signed_in: true, subject: "sam", claude_usage_scope: "subscription-a" };
    const claudeUsage = (name: UsageScenario) => {
      const usage = usageScenario(name);
      return { ...usage, providers: usage.providers.filter((p) => p.provider === "claude"), claude_usage_scope: account.claude_usage_scope };
    };
    const daemon = new FakeDaemon({
      account,
      repos: [{ repo_root: REPO, name: "proj" }], sessions: [session], workspaces: [root], usage: claudeUsage("normal"),
    });
    const first = reader(daemon, "claude");
    expect((await loadedReading()).dataset.provider).toBe("claude");
    first.stop();
    cleanup();

    const client = daemon.client();
    let finishLaunch!: (usage: Usage) => void;
    const launch = new Promise<Usage>((resolve) => { finishLaunch = resolve; });
    const refresh = vi.spyOn(client, "usage").mockReturnValue(launch);
    const second = reader(daemon, "claude", { client });
    expect(state()).toBe("reading");
    expect(bar()!.dataset.provider).toBe("claude");
    expect(refresh).toHaveBeenCalled();
    const empty = { providers: [], near: [], claude_usage_scope: account.claude_usage_scope };
    await act(async () => finishLaunch(empty));
    expect(state()).toBe("reading");

    let finishWake!: (usage: Usage) => void;
    const wake = new Promise<Usage>((resolve) => { finishWake = resolve; });
    let freshRequests = 0;
    const freshWake = () => { freshRequests++; return wake; };
    refresh.mockImplementation((fresh = true) => fresh ? freshWake() : Promise.resolve(empty));
    await act(async () => { fireEvent.focus(window); });
    expect(state()).toBe("reading");
    let finishCheck!: (usage: Usage) => void;
    const check = new Promise<Usage>((resolve) => { finishCheck = resolve; });
    refresh.mockImplementation((fresh = true) => fresh ? freshWake() : check);
    fireEvent.focus(window);
    expect(state()).toBe("checking");
    await act(async () => finishCheck(empty));
    expect(state()).toBe("reading");
    await act(async () => finishWake(claudeUsage("near")));
    expect(bar()!.textContent).toContain("63%");
    expect(freshRequests).toBe(1);

    const switched = { ...account, claude_usage_scope: "subscription-b" };
    const switchedUsage = { ...empty, claude_usage_scope: switched.claude_usage_scope };
    let finishOld!: (usage: Usage) => void;
    const oldRefresh = new Promise<Usage>((resolve) => { finishOld = resolve; });
    refresh.mockImplementation((fresh = true) => fresh ? oldRefresh : Promise.resolve(empty));
    await act(async () => { fireEvent.focus(window); });
    let finishSwitch!: (usage: Usage) => void;
    const switchRefresh = new Promise<Usage>((resolve) => { finishSwitch = resolve; });
    refresh.mockImplementation((fresh = true) => fresh ? switchRefresh : Promise.resolve(switchedUsage));
    await act(async () => { fireEvent.focus(window); });
    expect(state()).toBe("none");
    await act(async () => finishOld(claudeUsage("near")));
    expect(state()).toBe("none");
    await act(async () => finishSwitch(switchedUsage));
    expect(state()).toBe("none");

    second.stop();
    cleanup();
    daemon.data.account = switched;
    refresh.mockReturnValue(new Promise(() => {}));
    reader(daemon, "claude", { client });
    expect(state()).not.toBe("reading");
  });

  it("restores Codex weekly usage before launch refresh and after an empty response", async () => {
    const account = { signed_in: true, subject: "sam", codex_usage_scope: "codex-login" };
    const daemon = new FakeDaemon({
      account,
      repos: [{ repo_root: REPO, name: "proj" }], sessions: [session], workspaces: [root],
      usage: { ...usageScenario("normal"), ...account },
    });
    const first = reader(daemon, "codex");
    expect((await loadedReading()).dataset.provider).toBe("codex");
    first.stop();
    cleanup();

    const client = daemon.client();
    let finish!: (usage: Usage) => void;
    const pending = new Promise<Usage>((resolve) => { finish = resolve; });
    vi.spyOn(client, "usage").mockReturnValue(pending);
    reader(daemon, "codex", { client });
    expect(state()).toBe("reading");
    expect(bar()!.dataset.provider).toBe("codex");
    await act(async () => finish({ providers: [], near: [], ...account }));
    expect(state()).toBe("reading");
  });

  it("says nothing of Codex while its read is pending and retains verified Codex usage after an unknown refresh", async () => {
    const scopes = { claude_usage_scope: "claude-login", codex_usage_scope: "codex-login" };
    const { providers, near } = usageScenario("normal");
    const daemon = new FakeDaemon({
      account: { signed_in: true, subject: "sam", ...scopes },
      repos: [{ repo_root: REPO, name: "proj" }], sessions: [session], workspaces: [root],
      usage: { providers: providers.filter((p) => p.provider === "claude"), near, ...scopes },
    });
    const { baseUrl, token } = daemon.client();
    let finishCodex!: (response: Response) => void;
    const pending = new Promise<Response>((resolve) => { finishCodex = resolve; });
    const codex = providers.find((p) => p.provider === "codex")!;
    const codexResponse = (provider: typeof codex) => new Response(JSON.stringify({
      providers: [provider], near: [], codex_usage_scope: scopes.codex_usage_scope,
    }));
    let nextCodex: typeof codex = { ...codex, known: false, windows: [] };
    let codexRequests = 0;
    const client = new DaemonClient({ baseUrl, token, fetch: (input, init) => {
      const url = new URL(String(input));
      if (url.searchParams.has("codex_account_scope")) {
        codexRequests++;
        return codexRequests === 1 ? pending : Promise.resolve(codexResponse(nextCodex));
      }
      return daemon.fetch(input, init);
    } });
    reader(daemon, "codex", { client });
    // Claude's part is read; Codex's is still out.
    await screen.findByTestId("usage-settled");
    expect(state()).not.toBe("reading");
    await act(async () => { fireEvent.focus(window); });
    expect(state()).not.toBe("reading");
    expect(codexRequests).toBe(1);
    await act(async () => finishCodex(codexResponse({
      ...codex, windows: codex.windows.map((w) => w.minutes === 10080 ? { ...w, used: 98 } : w),
    })));
    expect(bar()!.dataset.provider).toBe("codex");
    expect(bar()!.dataset.tone).toBe("warn");

    await act(async () => { fireEvent.focus(window); });
    expect(codexRequests).toBe(2);
    expect(bar()!.dataset.provider).toBe("codex");
    expect(bar()!.dataset.tone).toBe("warn");

    nextCodex = codex;
    await act(async () => { fireEvent.focus(window); });
    expect(codexRequests).toBe(3);
    expect(bar()!.dataset.provider).toBe("codex");
    expect(bar()!.dataset.tone).toBe("ok");

    daemon.data.usage = { ...daemon.data.usage, codex_usage_scope: "another-codex-login" };
    await act(async () => { fireEvent.focus(window); });
    expect(codexRequests).toBe(4);
    expect(state()).not.toBe("reading");
  });

  it("follows the engine on a gentle poll: the reading warns and calms as usage changes", async () => {
    const daemon = new FakeDaemon({ repos: [{ repo_root: REPO, name: "proj" }], sessions: [session], workspaces: [root], usage: usageScenario("normal") });
    const { open } = reader(daemon, "claude", { pollMs: 40 });
    await waitFor(() => expect(usageAsked(daemon)).toBeGreaterThan(0));
    await waitFor(() => expect(bar()?.dataset.tone).toBe("ok"));
    daemon.data.usage = usageScenario("near");
    await waitFor(() => expect(bar()?.dataset.tone).toBe("warn"));
    fireEvent.click(bar()!);
    expect(open).toHaveBeenCalledTimes(1);
    daemon.data.usage = usageScenario("normal");
    await waitFor(() => expect(bar()?.dataset.tone).toBe("ok"));
  });

  it("is never asked per bus event: a burst of events costs no usage requests", async () => {
    const daemon = new FakeDaemon({ repos: [{ repo_root: REPO, name: "proj" }], sessions: [session], workspaces: [root], usage: usageScenario("near") });
    const { client, store, sync } = connectDaemon(daemon);
    render(
      inTestContext(<><UsageProvider client={client} pollMs={60_000}>
              <Sidebar route={{ screen: "new" }} navigate={vi.fn()} refresh={sync.refresh} />
              <Settled />
            </UsageProvider></>, { client, store }, { daemon: true, sessions: true }),
    );
    await screen.findByTestId("usage-settled");
    const before = usageAsked(daemon);
    for (let i = 0; i < 30; i++) daemon.publish("agent.status", { agent_id: "sup1", payload: { status: i % 2 ? "idle" : "processing" } });
    // The sessions feed follows the bus; usage stays put.
    await waitFor(() => expect(daemon.requests.filter((r) => r.path === "/sessions").length).toBeGreaterThan(1));
    expect(usageAsked(daemon)).toBe(before);
    expect(before).toBeLessThanOrEqual(2);
  });
});
