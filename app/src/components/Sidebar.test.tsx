import { connectDaemon, inTestContext } from "../test/harness";
import { act, cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, onTestFinished, vi } from "vitest";
import { DaemonClient } from "../api/client";
import type { Forecast, GoalDTO, InboxItemDTO, SessionDTO, WorkspaceDTO } from "../api/schema";
import type { AppUpdates } from "../api/tauri";
import { settingsTab, type Route } from "../routes";
import { SessionsProvider } from "../store/sessions";
import { UsageProvider } from "../store/usage";
import { BASE_URL, FakeDaemon, TOKEN, freshProviders, type DaemonData } from "../test/fakeDaemon";
import { REPO, permission, permissionInTerminal, question, root, waiting, worker } from "../test/fixtures";
import { usageScenario } from "../test/usage";
import { AppUpdateProvider } from "./AppUpdateBanner";
import { PAUSED_KEY, SPLIT_KEY, Sidebar, roleOf } from "./Sidebar";
import { sidebarChanges } from "./SessionContext";
import { when } from "../screens/Account/usage";
import { sessionTree } from "../screens/Session/tree";
import { DirectPeopleProvider } from "../screens/Chat/sidebarPeople";

beforeEach(() => localStorage.clear());
afterEach(cleanup);

const live: SessionDTO = { id: "sup1", workspace_id: "proj", profile: "supervisor", status: "idle", mode: "interactive", created_at: 0, goal: "Ship ls --json" };
const paused: SessionDTO = { ...live, id: "sup0", status: "paused", status_since: Date.now() / 1000 - 2 * 86400, goal: "Refactor the cache" };
const child = { ...worker.agents![0], id: "c1", parent_id: "w1" };
const goal: GoalDTO = { root_id: "sup1", enabled: true, goal: "Ship ls --json", state: "running", progress: 3, milestones: [{ id: 1, position: 1, title: "Parse flags", status: "passed", check_cmd: "npm test" }, { id: 2, position: 2, title: "Print JSON", status: "running", check_cmd: "npm run build" }] };

function mount(data: Partial<DaemonData>, route: Route = { screen: "new" }, fetch?: (daemon: FakeDaemon) => typeof globalThis.fetch, openUrl?: (url: string) => Promise<void>) {
  const daemon = new FakeDaemon({ repos: [{ repo_root: REPO, name: "proj" }], sessions: [live, paused], ...data });
  const client = new DaemonClient({ baseUrl: BASE_URL, token: TOKEN, fetch: fetch?.(daemon) ?? daemon.fetch });
  const { store, sync } = connectDaemon(daemon, client);
  const navigate = vi.fn();
  const at = (route: Route) =>
    inTestContext(<><AppUpdateProvider updates={{} as AppUpdates}>
            <SessionsProvider client={client}>
              <UsageProvider client={client}>
                <DirectPeopleProvider client={client}>
                  <Sidebar route={route} navigate={navigate} refresh={sync.refresh} openUrl={openUrl} />
                </DirectPeopleProvider>
              </UsageProvider>
            </SessionsProvider>
          </AppUpdateProvider></>, { client, store }, { daemon: true, providers: true });
  const { rerender } = render(at(route));
  return { daemon, sync, navigate, store, go: (route: Route) => rerender(at(route)) };
}

/* A provider's forecast as GET /routing carries it; a run-out time gives it one window that runs out. */
const forecastOf = (provider: string, state: Forecast["state"], exhausts_at: number | null = null): Forecast => ({
  provider, state, model: null, next_expiry: null, governing_window: exhausts_at ? "weekly" : null,
  windows: exhausts_at ? [{ scope: "weekly", used: 84, observed_at: Date.now() / 1000, confident: true, exhausts_at, projected_percent: 120, remaining_per_day: null, resets_at: null, reason: null }] : [],
});

const agentRow = (id: string) => document.querySelector<HTMLButtonElement>(`button[data-tree-agent="${id}"]`);
const sessionRow = (id: string) => document.querySelector<HTMLButtonElement>(`button[data-tree-session="${id}"]`);
const list = () => screen.getByRole("navigation", { name: "Sessions" });
const place = (name: string) => document.querySelector<HTMLElement>(`[data-place="${name}"]`)!;

describe("Sidebar", () => {
  it("names blank direct rows and drops a roster that answers after an account switch", async () => {
    const state = { on: true, org: "team", link: "live" as const, me: { sub: "one" },
      conversations: [{ conv: "pair", type: "dm" }, { conv: "pending", type: "dm" }] };
    let finish!: (response: Response) => void;
    let started!: () => void;
    const pending = new Promise<Response>((resolve) => { finish = resolve; });
    const requested = new Promise<void>((resolve) => { started = resolve; });
    const { daemon, store } = mount({ chat: { state, messages: {}, threads: {}, pending: [], people: [],
      members: { pair: [{ sub: "one", name: "Self Person" }, { sub: "maya", name: "Maya Chen" }] },
    } }, { screen: "new" }, (daemon) => (input, init) => {
      const url = new URL(String(input));
      if (url.pathname.endsWith("/pending/members") && url.searchParams.get("expected_sub") === "one") {
        started();
        return pending;
      }
      return daemon.fetch(input, init);
    });
    await act(async () => store.dispatch({ type: "chat_state", state }));
    fireEvent.click(place("chat"));
    const list = screen.getByRole("list", { name: "Direct messages" });
    const pair = await within(list).findByRole("button", { name: "Maya Chen" });
    expect(within(pair).getByText("MC")).toBeTruthy();
    expect(within(pair).queryByText("SP")).toBeNull();
    await requested;

    const switched = { ...state, me: { sub: "two" }, conversations: [{ conv: "pending", type: "dm" }] };
    daemon.data.chat!.state = switched;
    await act(async () => store.dispatch({ type: "chat_state", state: switched }));
    await act(async () => { finish(Response.json({ members: [{ sub: "secret", name: "Private Person" }] })); });
    expect(screen.queryByRole("button", { name: "Private Person" })).toBeNull();
    expect(screen.getByRole("button", { name: "Direct message" })).toBeTruthy();
  });

  it("locks the row of the session kept private, and no other", async () => {
    const state = { on: true, org: "team", link: "live" as const, me: { sub: "me" }, conversations: [] };
    const { store, daemon } = mount({ workspaces: [root], sessions: [live, { ...live, id: "sup2" }], chat: { state, messages: {}, threads: {}, pending: [], members: {}, people: [],
      sessions: { sup1: { root_id: "sup1", private: true }, sup2: { root_id: "sup2", private: false } } } });
    await act(async () => store.dispatch({ type: "chat_state", state }));
    expect(await within(sessionRow("sup1")!).findByTestId("session-lock")).toBeTruthy();
    expect(within(sessionRow("sup2")!).queryByTestId("session-lock")).toBeNull();
    // Switched off elsewhere: the daemon's word takes the lock away.
    daemon.data.chat!.sessions!.sup1.private = false;
    act(() => void daemon.publish("chat.changed", { payload: { org: "team", what: "session", session: "sup1" } }));
    await waitFor(() => expect(screen.queryByTestId("session-lock")).toBeNull());
  });

  it.each([["held here before", true, 1], ["never used here", false, 0]] as const)("says where channels would be that Team chat is off: %s", async (_case, was_on, shown) => {
    const state = { on: false, why_off: "chat_off", org: "team", was_on, conversations: [] };
    const { store, navigate } = mount({ chat: { state, messages: {}, threads: {}, pending: [], members: {}, people: [] } });
    await act(async () => store.dispatch({ type: "chat_state", state }));
    const off = screen.queryAllByTestId("chat-off");
    expect(off).toHaveLength(shown);
    if (!shown) return;
    fireEvent.click(place("chat"));
    fireEvent.click(within(off[0]).getByRole("button"));
    expect(navigate).toHaveBeenCalledWith({ screen: "settings", tab: "organization" });
  });

  it("a place's name leaves the list it opened in view until the pointer comes back", async () => {
    mount({});
    await act(async () => {});
    const button = place("sessions");
    const tip = () => within(button).queryByTestId("place-tip");
    fireEvent.mouseEnter(button);
    act(() => button.focus());
    expect(tip()).toBeTruthy();
    fireEvent.click(button);
    expect(tip()).toBeNull();
    // Tab goes on with the pointer still there: the end of one is no reason to show it for the other.
    act(() => button.blur());
    expect(tip()).toBeNull();
    fireEvent.mouseLeave(button);
    fireEvent.mouseEnter(button);
    expect(tip()).toBeTruthy();
    // The other way round: the pointer goes with the focus still there.
    act(() => button.focus());
    fireEvent.click(button);
    fireEvent.mouseLeave(button);
    expect(tip()).toBeNull();
  });

  it("a list open over a narrow window's page goes when its session's review opens under it", async () => {
    vi.stubGlobal("innerWidth", 760);
    onTestFinished(() => { vi.unstubAllGlobals(); });
    const onSession: Route = { screen: "session", root: "sup1", repo: REPO };
    const { go } = mount({ workspaces: [root] }, onSession);
    await act(async () => {});
    fireEvent.click(place("sessions"));
    expect(screen.getByTestId("side-panel").dataset.peek).toBe("open");
    go({ ...onSession, agent: "sup1", sheet: { kind: "review" } });
    expect(screen.getByTestId("side-panel").dataset.peek).toBe("closed");
  });

  it("lists the company channel first among channels, whatever its name", async () => {
    const state = { on: true, org: "team", me: { sub: "me" }, conversations: [
      { conv: "c_alpha", type: "channel", name: "alpha" },
      { conv: "c_all", type: "channel", name: "zeta", company: true },
    ] };
    const { store } = mount({ chat: { state, messages: {}, threads: {}, pending: [], members: {}, people: [] } });
    await act(async () => store.dispatch({ type: "chat_state", state }));
    expect(store.getState().chat.order).toEqual(["c_all", "c_alpha"]);
  });

  it("uses the open session supervisor's provider even before its model is known", async () => {
    const { sync } = mount({
      workspaces: [{ ...root, agents: [{ ...root.agents![0], provider: "codex", model: null }] }, worker],
      usage: usageScenario("near"),
    }, { screen: "session", root: "sup1", repo: REPO, agent: "w1" });
    await waitFor(() => expect(screen.getByTestId("profile-usage").dataset.state).toBe("reading"));
    expect(screen.getByTestId("profile-usage").dataset.provider).toBe("codex");
    sync.stop();
    cleanup();

    // A remembered context session does not choose usage outside a session route.
    mount({
      workspaces: [{ ...root, agents: [{ ...root.agents![0], provider: "codex", model: "gpt-5" }] }],
      usage: usageScenario("near"),
    });
    await waitFor(() => expect(screen.getByTestId("profile-usage").dataset.state).toBe("reading"));
    expect(screen.getByTestId("profile-usage").dataset.provider).toBe("claude");
  });

  it("shows the session provider by name, without a percentage, when it has no weekly reading", async () => {
    const usage = usageScenario("near");
    usage.providers = usage.providers.map((provider) => provider.provider === "claude"
      ? { ...provider, windows: provider.windows.filter((window) => window.minutes !== 10080) }
      : provider);
    mount({
      workspaces: [{ ...root, agents: [{ ...root.agents![0], model: "claude-opus-4-7" }] }], usage,
    }, { screen: "session", root: "sup1", repo: REPO });
    await act(async () => {});
    await waitFor(() => expect(screen.getByTestId("usage-warning-dot")).toBeTruthy());
    expect(screen.getByTestId("profile-usage").dataset.provider).toBe("claude");
    expect(screen.getByTestId("profile-usage").textContent).not.toContain("%");
  });

  it("running agents count is the agents its rows show at work: no idle one, and none that belongs to no session", async () => {
    const at = (status: string) => ({ ...root, agents: [{ ...root.agents![0], status }] });
    const review = { ...worker, id: "pr-review", agents: [{ ...worker.agents![0], id: "r1", mode: "review", parent_id: null }] };
    const { store } = mount({ workspaces: [at("processing"), worker, review] });
    await screen.findByLabelText("2 agents running");

    act(() => store.dispatch({ type: "snapshot", workspaces: [at("idle"), worker, review] }));
    expect(screen.getByLabelText("1 agent running")).toBeTruthy();

    act(() => store.dispatch({ type: "snapshot", workspaces: [{ ...root, agents: [{ ...root.agents![0], status: "paused" }] }, worker] }));
    expect(screen.getByLabelText("1 agent running").getAttribute("title")).toBe("1 agent running");

    act(() => store.dispatch({ type: "snapshot", workspaces: [{ ...root, agents: [{ ...root.agents![0], status: "paused" }] }, { ...worker, agents: [{ ...worker.agents![0], status: "done" }] }] }));
    expect(screen.queryByLabelText(/agent[s]? running/)).toBeNull();
  });
  it("does not substitute another session's context when the selected session disappears", async () => {
    const { daemon } = mount({ sessions: [live, paused] }, { screen: "session", root: "sup1", repo: REPO });
    await act(async () => {});
    expect(screen.getByRole("button", { name: "Rename session" })).toBeTruthy();
    await act(async () => {
      daemon.data.sessions = [paused];
      daemon.publish("session.closed", { root_id: "sup1" });
    });
    expect(sessionRow("sup1")).toBeNull();
    expect(screen.getByTestId("session-context").textContent).not.toContain(paused.goal);
    expect(screen.queryByRole("button", { name: "Rename session" })).toBeNull();
  });
  it("sidebar foot is one row with the profile pill and terminal, even with provider problems", async () => {
    const { sync, store, navigate } = mount({ account: { signed_in: true, name: "Alex Brown" }, usage: usageScenario("normal"), providers: freshProviders({ claude: { path: "/bin/claude", version: "2" } }) });
    await waitFor(() => expect(store.getState().account?.name).toBe("Alex Brown"));
    const pill = screen.getByTestId("profile-pill");
    await waitFor(() => expect(within(pill).getByTestId("profile-usage").dataset.state).toBe("reading"));
    expect(pill.tagName).toBe("BUTTON");
    expect(pill.textContent).toContain("AB");
    expect(pill.querySelector("button")).toBeNull();
    expect(screen.queryByTestId("provider-problem")).toBeNull();
    expect(screen.queryByTestId("usage-warning-dot")).toBeNull();
    fireEvent.click(pill);
    expect(navigate).toHaveBeenLastCalledWith({ screen: "account", section: "usage", ask: expect.any(Number) });
    act(() => store.dispatch({ type: "app_update", status: { automatic: true, version: "0.6.2", available: { version: "0.6.3", notes: null }, later: true, pending: null, updated: null, last_checked: null, checking: false } }));
    expect(screen.queryByTestId("app-update-pill")).toBeNull();
    sync.stop();
    cleanup();
    mount({ usage: usageScenario("several"), providers: freshProviders({ claude: { path: "/bin/claude", version: "2" }, codex: { path: "/bin/codex", version: "1", signed_in: false } }) });
    await waitFor(() => expect(screen.getByTestId("sidebar-foot").children).toHaveLength(1));
    expect(screen.queryByTestId("provider-problem")).toBeNull();
    expect(within(screen.getByTestId("sidebar-foot-row")).getByTestId("profile-pill")).toBeTruthy();
    expect(screen.getByTestId("usage-warning-dot")).toBeTruthy();
  });
  it("sidebar foot Settings gear opens General unless Team chat is on", () => {
    const { navigate, store } = mount({});
    const foot = screen.getByTestId("sidebar-foot");
    const openSettings = () => {
      fireEvent.click(within(foot).getByRole("button", { name: "Settings" }));
      return settingsTab(navigate.mock.lastCall![0]);
    };
    expect(openSettings()).toBe("general");
    act(() => store.dispatch({ type: "chat_state", state: { on: true } }));
    expect(openSettings()).toBe("notifications");
  });
  it("sidebar foot shows a Paused marker beside the name while notifications are paused", () => {
    const { store } = mount({});
    const foot = screen.getByTestId("sidebar-foot");
    expect(foot.querySelector("[data-paused]")).toBeNull();
    act(() => store.dispatch({ type: "chat_me", me: { sub: "u_me", notify: "all", pause_until: Date.now() / 1000 + 3600 } }));
    expect(foot.querySelector("[data-paused]")).toBeTruthy();
  });
  it("the Paused marker clears itself when the pause ends, with nothing else re-rendering the idle app", () => {
    vi.useFakeTimers();
    onTestFinished(() => { vi.useRealTimers(); });
    const { store } = mount({});
    act(() => store.dispatch({ type: "chat_me", me: { sub: "u_me", notify: "all", pause_until: Date.now() / 1000 + 60 } }));
    const foot = screen.getByTestId("sidebar-foot");
    expect(foot.querySelector("[data-paused]")).toBeTruthy();
    act(() => { vi.advanceTimersByTime(61_000); });
    expect(foot.querySelector("[data-paused]")).toBeNull();
  });
  it("puts the open supervisor's provider first, each with its forecast status", async () => {
    mount({
      workspaces: [{ ...root, agents: [{ ...root.agents![0], provider: "claude", model: null }] }, worker],
      usage: usageScenario("normal"),
      routingForecast: [forecastOf("claude", "shortfall", Date.now() / 1000 + 86400), forecastOf("codex", "on_track")],
      routingSaving: ["claude"],
    }, { screen: "session", root: "sup1", repo: REPO, agent: "w1" });
    await waitFor(() => expect(screen.getAllByTestId("usage-provider").map((p) => p.dataset.state)).toEqual(["warn", "ok"]));
    expect(screen.getAllByTestId("usage-provider").map((p) => p.dataset.provider)).toEqual(["claude", "codex"]);
  });
  it.each([
    ["on_track", [], "ok"],
    ["shortfall", [], "ok"],
    ["shortfall", ["claude"], "warn"],
    ["limited", [], "limit"],
    ["unknown", [], "unknown"],
  ] as const)("reads a %s forecast, the daemon saving %j, as %s", async (state, saving, status) => {
    mount({ usage: usageScenario("normal"), routingForecast: [forecastOf("claude", state)], routingSaving: [...saving] });
    const claude = () => screen.getAllByTestId("usage-provider").find((p) => p.dataset.provider === "claude");
    await waitFor(() => expect(claude()?.dataset.state).toBe(status));
  });
  it("Antigravity's reading is its fullest grouped weekly window, named in full in the footer's label", async () => {
    const now = Date.now() / 1000;
    const usage = usageScenario("normal");
    const weekly = (name: string, used: number) => ({ used, resets_at: now + 86400, minutes: 10080, name, short: name });
    const agy = { provider: "antigravity", known: true, limited: false, limited_until: null, updated_at: now, windows: [weekly("Claude weekly", 12), weekly("Gemini weekly", 26)] };
    mount({ usage: { ...usage, providers: usage.providers.map((p) => (p.provider === "antigravity" ? agy : p)) }, routingForecast: [forecastOf("antigravity", "on_track")] });
    await waitFor(() => expect(screen.getAllByTestId("usage-provider").find((p) => p.dataset.provider === "antigravity")?.dataset.state).toBe("ok"));
    expect(screen.getByRole("button", { name: /Antigravity On track, 26% used/ })).toBeTruthy();
  });
  it("a connected provider that has reported nothing still shows, neutral", async () => {
    const unknownReading = (provider: string) => ({ provider, known: false, limited: false, limited_until: null, updated_at: null, windows: [] });
    mount({
      usage: { providers: [unknownReading("claude"), unknownReading("antigravity")], near: [] },
      providers: freshProviders({ claude: { path: "/bin/claude", version: "2" }, antigravity: { path: "/bin/agy", version: "1" } }),
    });
    await waitFor(() => expect(screen.getAllByTestId("usage-provider").map((p) => p.dataset.state)).toEqual(["unknown", "unknown"]));
  });
  it("a connected provider with no weekly reading shows neutral", async () => {
    const now = Date.now() / 1000;
    const usage = usageScenario("normal");
    const fiveHour = { provider: "claude", known: true, limited: false, limited_until: null, updated_at: now, windows: [{ used: 36, resets_at: now + 3600, minutes: 300, name: "5-hour", short: "5h" }] };
    mount({ usage: { ...usage, providers: usage.providers.map((p) => (p.provider === "claude" ? fiveHour : p)) } });
    await waitFor(() => expect(screen.getAllByTestId("usage-provider").find((p) => p.dataset.provider === "claude")?.dataset.state).toBe("unknown"));
  });
  it("a confirmed limit is shown in red, ahead of a fuller reading, over a forecast that says otherwise, with its reset", async () => {
    mount({ usage: usageScenario("several"), providers: freshProviders({ antigravity: { path: "/bin/agy", version: "1" } }), routingForecast: [forecastOf("antigravity", "on_track"), forecastOf("codex", "shortfall", Date.now() / 1000 + 86400)], routingSaving: ["codex"] });
    // Codex's forecast arriving means the footer has read the forecasts, so a red that is only the pre-forecast state shows here.
    await waitFor(() => expect(screen.getAllByTestId("usage-provider").find((p) => p.dataset.provider === "codex")?.dataset.state).toBe("warn"));
    expect(screen.getAllByTestId("usage-provider").find((p) => p.dataset.provider === "antigravity")?.dataset.state).toBe("limit");
    expect(screen.getByRole("tooltip").querySelector('[data-provider="antigravity"]')?.textContent).toContain("Resets");
  });
  it("the run-out comes from the governing window, not an earlier non-binding one", async () => {
    const now = Date.now() / 1000;
    const window = (scope: string, exhausts_at: number) => ({ scope, used: 84, observed_at: now, confident: true, exhausts_at, projected_percent: 120, remaining_per_day: null, resets_at: null, reason: null });
    const forecast: Forecast = { provider: "claude", state: "shortfall", model: null, next_expiry: null, governing_window: "weekly", windows: [window("5h", now + 3600), window("weekly", now + 86400)] };
    mount({ usage: usageScenario("normal"), routingForecast: [forecast], routingSaving: ["claude"] });
    await waitFor(() => expect(screen.getAllByTestId("usage-provider").find((p) => p.dataset.provider === "claude")?.dataset.state).toBe("warn"));
    const tip = screen.getByRole("tooltip").textContent ?? "";
    expect(tip).toContain(`May run out ${when(now + 86400, now)}`);
    expect(tip).not.toContain(`May run out ${when(now + 3600, now)}`);
  });
  it("a failed forecast read makes the provider's status neutral again", async () => {
    let fail = false;
    mount({ usage: usageScenario("normal"), routingForecast: [forecastOf("claude", "shortfall", Date.now() / 1000 + 86400)], routingSaving: ["claude"] }, { screen: "new" }, (daemon) => (input, init) =>
      fail && new URL(String(input)).pathname.endsWith("/routing") ? Promise.resolve(new Response("{}", { status: 500 })) : daemon.fetch(input, init));
    const claude = () => screen.getAllByTestId("usage-provider").find((p) => p.dataset.provider === "claude");
    await waitFor(() => expect(claude()?.dataset.state).toBe("warn"));
    fail = true;
    fireEvent.focus(window);
    await waitFor(() => expect(claude()?.dataset.state).toBe("unknown"));
  });
  it("the tooltip names each provider in full, with its usage, and is linked to the footer button", async () => {
    mount({ usage: usageScenario("normal"), routingForecast: [forecastOf("claude", "shortfall", Date.now() / 1000 + 86400)], routingSaving: ["claude"] });
    await waitFor(() => expect(screen.getAllByTestId("usage-provider").find((p) => p.dataset.provider === "claude")?.dataset.state).toBe("warn"));
    const tip = screen.getByRole("tooltip");
    expect(screen.getByRole("button", { name: /^Open Account Usage/ }).getAttribute("aria-describedby")).toBe(tip.id);
    expect(tip.querySelector('[data-provider="claude"]')?.textContent).toContain("Claude");
    expect(tip.querySelector('[data-provider="claude"]')?.textContent).toContain("9%");
    expect(tip.querySelector('[data-provider="codex"]')?.textContent).toContain("41%");
  });
  it("a click on the footer opens Account › Usage", async () => {
    const { navigate } = mount({ usage: usageScenario("normal") });
    await waitFor(() => expect(screen.getAllByTestId("usage-provider")).toHaveLength(2));
    fireEvent.click(screen.getByRole("button", { name: /^Open Account Usage/ }));
    expect(navigate).toHaveBeenLastCalledWith({ screen: "account", section: "usage", ask: expect.any(Number) });
  });
  it("a single provider keeps its one reading as text, with no second name", async () => {
    const usage = usageScenario("normal");
    usage.providers = usage.providers.filter((p) => p.provider === "claude");
    mount({ usage });
    await waitFor(() => expect(screen.getByTestId("profile-usage").dataset.state).toBe("reading"));
    expect(screen.queryAllByTestId("usage-provider")).toHaveLength(0);
    expect(screen.getByTestId("profile-usage").textContent).toContain("Claude");
  });
  it.each([
    ["processing", null, undefined, "Working"],
    ["idle", "working", undefined, "Working"],
    ["idle", "checks", undefined, "Checking"],
    ["idle", "review", undefined, "Reviewing"],
    ["idle", "merging", undefined, "Merging"],
    ["idle", null, undefined, undefined],
    ["paused", "review", undefined, undefined],
    ["failed", "review", undefined, "Failed"],
    ["paused", "review", "done", "Done"],
    ["idle", "merging", "done", "Done"],
  ])("session status word: %s / %s / %s reads as %s", async (status, stage, goal_phase, word) => {
    mount({ workspaces: [{ ...root, agents: [{ ...root.agents![0], model: "claude-sonnet-4", model_display: "Claude Sonnet", status: status === "processing" ? "processing" : root.agents![0].status }] }, worker], sessions: [{ ...live, status }], goal: { ...goal, stage, goal_phase } }, { screen: "session", root: "sup1", repo: REPO });
    const label = () => within(sessionRow("sup1")!).queryByTestId("session-status");
    await waitFor(() => expect(label()?.textContent).toBe(word));
    const row = sessionRow("sup1")!;
    expect(label()?.dataset.state).toBe(word?.toLowerCase());
    const rested = status === "paused" || status === "failed";
    expect(row.querySelector(".supervisor-tag")).toBeNull();
    if (!rested) expect(within(row).getByTestId("session-title").title).toContain("Claude Sonnet");
  });

  it("a session at rest on its supervisor's lapsed sign-in needs the person", async () => {
    const failed = { ...root, agents: [{ ...root.agents![0], status: "failed", failed_why: "auth" }] };
    mount({ workspaces: [failed], sessions: [{ ...live, status: "failed" }] }, { screen: "session", root: "sup1", repo: REPO, agent: "sup1" });
    await waitFor(() => expect(sessionRow("sup1")?.querySelector<HTMLElement>("[data-mark]")?.dataset.mark).toBe("needs"));
  });

  // A session's mark: a person's turn, then what stopped, then what works, from any agent in it.
  const dead = { status: "idle", alive: false };
  const waits = { status: "waiting" };
  const works = { status: "processing" };
  const reported = { status: "idle", reported: true };
  it.each<[string, { status: string; asking?: boolean }, { status: string; failed_why?: string; reported?: boolean; alive?: boolean; ws?: Partial<WorkspaceDTO> }[], string]>([
    ["a lapsed sign-in is the person's to fix", works, [{ status: "failed", failed_why: "auth" }], "needs"],
    ["any other failure is stopped", works, [{ status: "failed", failed_why: "model" }], "stopped"],
    ["a prompt outranks a stopped and a working worker", works, [works, dead, waits], "needs"],
    ["the supervisor's own question counts", { status: "idle", asking: true }, [works], "needs"],
    ["a report nobody else reviews is the person's", works, [reported], "needs"],
    ["so is a review the engine hands over", works, [{ ...reported, ws: { autopilot: true, review_state: "needs you: no reviewer could start" } }], "needs"],
    ["a stopped worker outranks a working one", works, [works, dead], "stopped"],
    ["a prompt whose process is gone is stopped", works, [{ ...waits, alive: false }], "stopped"],
    ["checks move on by themselves", { status: "idle" }, [{ ...reported, ws: { review_state: "checks running" } }], "working"],
    ["a finished worker is ignored once its process ends", { status: "idle" }, [{ ...reported, alive: false, ws: { review: "approved" } }], "none"],
    ["paused, its agents are stopped with it", { status: "paused" }, [dead], "none"],
    ["nothing to say", { status: "idle" }, [{ status: "idle" }], "none"],
  ])("one mark for a session: %s", async (_, supervisor, workers, mark) => {
    const { store } = mount({ workspaces: [root], sessions: [live] });
    await waitFor(() => expect(sessionRow("sup1")).toBeTruthy());
    act(() => {
      store.dispatch({ type: "snapshot", workspaces: [
        { ...root, asking: supervisor.asking ? "sup1" : null, agents: [{ ...root.agents![0], status: supervisor.status }] },
        ...workers.map(({ alive: _alive, ws, ...agent }, i) => ({ ...worker, id: `proj/w${i}`, review_state: null, ...ws, agents: [{ ...worker.agents![0], id: `w${i}`, ...agent }] })),
      ] });
      store.dispatch({ type: "stream", message: { type: "liveness", agents: Object.fromEntries(workers.map((w, i) => [`w${i}`, w.alive ?? true])) } });
    });
    const shown = within(sessionRow("sup1")!).getByTestId("session-mark");
    expect(shown.querySelector<HTMLElement>("[data-mark]")!.dataset.mark).toBe(mark);
    // Never by its look alone: it says it too.
    expect(!!within(shown).queryByRole("img")).toBe(mark !== "none");
  });

  it("no drift mark: a drifting session has none with or without a PR", async () => {
    const { sync } = mount({ workspaces: [root, worker], sessions: [live], goal: { ...goal, drifting: true } as typeof goal });
    const row = await screen.findByTestId("tree-session-sup1");
    await waitFor(() => expect(row.querySelector("[data-testid='session-title']")).toBeTruthy());
    expect(row.querySelector('[data-state="drifting"]')).toBeNull();
    expect(screen.queryByTestId("session-pr")).toBeNull();

    sync.stop();
    cleanup();
    mount({ workspaces: [root, worker], sessions: [live], goal: { ...goal, drifting: true, pr_url: "https://github.com/o/r/pull/390", pr_state: { number: 390, state: "ready", done: 2, total: 2 } } as typeof goal });
    const prRow = await screen.findByTestId("tree-session-sup1");
    await screen.findByTestId("session-pr");
    expect(prRow.querySelector('[data-state="drifting"]')).toBeNull();
  });

  it.each([
    [{ number: 391, state: "ci", done: 14, total: 18 }, "PR #391 · In CI, 14 of 18"],
    [{ number: 387, state: "ready", done: 4, total: 4 }, "PR #387 · Ready to merge"],
    [{ number: 389, state: "failed", done: 5, total: 6 }, "PR #389 · CI failed"],
    [{ number: 391, state: "unknown", done: 0, total: 0 }, "PR #391"],
    [undefined, null],
  ])("pr line: %j reads %s", async (pr_state, text) => {
    const openUrl = vi.fn(async () => undefined);
    const url = "https://github.com/o/r/pull/391";
    const { navigate } = mount({ workspaces: [root, { ...worker, agents: [{ ...worker.agents![0], status: "done" }] }], sessions: [live], goal: { ...goal, goal_phase: "pr_open", pr_url: url, pr_state } }, undefined, undefined, openUrl);
    await waitFor(() => expect(within(sessionRow("sup1")!).queryByTestId("session-status")).toBeNull());
    if (text === null) {
      await waitFor(() => expect(sessionRow("sup1")).toBeTruthy());
      expect(screen.queryByTestId("session-pr")).toBeNull();
      return;
    }
    const line = await screen.findByTestId("session-pr");
    expect(line.textContent).toBe(text);
    expect(line.dataset.state).toBe(pr_state?.state);
    // Only the PR's number leaves the app; the rest of the line is the supervisor's row.
    fireEvent.click(line);
    expect(openUrl).not.toHaveBeenCalled();
    expect(navigate).toHaveBeenCalledExactlyOnceWith({ screen: "session", root: "sup1", repo: REPO, agent: "sup1" });
    fireEvent.click(within(line).getByRole("button"));
    expect(openUrl).toHaveBeenCalledExactlyOnceWith(url);
    expect(navigate).toHaveBeenCalledTimes(1);
  });

  it.each([
    ["processing", "done", true, "failed", 0, "fixing"],
    ["idle", "processing", true, "failed", 0, "fixing"],
    ["paused", "processing", true, "failed", 0, "fixing"],
    ["idle", "processing", false, "failed", 0, "failed"],
    ["processing", "done", true, "failed", 2, "pushing"],
    ["processing", "processing", true, "ci", 2, "ci"],
  ])("Fixing CI follows session activity and PR progress: %s / %s / %s / %s / %s", async (status, workerStatus, workerAlive, state, unpushed, expected) => {
    const { store } = mount({
      workspaces: [{ ...root, agents: [{ ...root.agents![0], status }] }, { ...worker, agents: [{ ...worker.agents![0], status: workerStatus }] }],
      sessions: [{ ...live, status }],
      goal: { ...goal, pr_url: "https://github.com/o/r/pull/413", pr_state: { number: 413, state, done: 1, total: 2, unpushed, failed_checks: ["build"] } },
    });
    await act(async () => {});
    act(() => store.dispatch({ type: "stream", message: { type: "liveness", agents: { w1: workerAlive } } }));
    const line = await screen.findByTestId("session-pr");
    expect(line.dataset.state).toBe(expected);
    if (expected === "fixing") {
      expect(line.title).toContain("build");
    }
  });

  it("names the selected session in its context at once, while its goal is still loading", async () => {
    mount({}, { screen: "session", root: "sup0", repo: REPO }, (daemon) => (url, init) => (String(url).includes("/goal") ? new Promise(() => {}) : daemon.fetch(url, init)));
    await waitFor(() => expect(screen.getByTestId("session-context").textContent).toContain("Refactor the cache"));
  });

  it("always lists an active session's workers under it, and opens the supervisor from anywhere on its row, the mark included", async () => {
    const supervisor = { ...worker.agents![0], profile: "supervisor-sonnet", role: "supervisor", milestone: "Release page", model_display: "Claude Sonnet" };
    const { navigate } = mount({ workspaces: [root, { ...worker, agents: [supervisor, child] }] });
    await waitFor(() => expect(agentRow("c1")).toBeTruthy());
    expect(agentRow("sup1")).toBeNull();
    expect(agentRow("w1")!.closest("ul")!.parentElement!.dataset.session).toBe("sup1");
    expect(agentRow("c1")!.closest("ul")!.parentElement).toBe(agentRow("w1")!.closest("li"));
    expect(agentRow("w1")!.closest("li")!.classList.contains("session-tree-node")).toBe(true);
    expect(agentRow("c1")!.closest("li")!.classList.contains("session-tree-node")).toBe(true);
    expect(within(agentRow("w1")!).getByTestId("agent-role").dataset).toMatchObject({ role: "supervisor", modelName: "Claude Sonnet" });
    expect(agentRow("w1")!.querySelector('[data-avatar="brindle"]')).toBeTruthy();
    expect(agentRow("w1")!.querySelector(".supervisor-tag")).toBeNull();
    // SessionGoal's block wrapper fills the row; its button must fill that wrapper.
    expect(sessionRow("sup1")!.classList.contains("w-full")).toBe(true);
    for (const target of [within(sessionRow("sup1")!).getByTestId("session-mark"), sessionRow("sup1")!]) {
      navigate.mockClear();
      fireEvent.click(target);
      expect(navigate).toHaveBeenCalledExactlyOnceWith({ screen: "session", root: "sup1", repo: REPO, agent: "sup1" });
      expect(agentRow("w1")).toBeTruthy();
      expect(agentRow("c1")).toBeTruthy();
    }
  });

  it("uses the short goal summary on one line and copies the full goal", async () => {
    const writeText = vi.fn().mockResolvedValue(undefined);
    Object.defineProperty(navigator, "clipboard", { value: { writeText }, configurable: true });
    const { navigate } = mount({ workspaces: [root], goal: { ...goal, summary: "CLI polish" } as GoalDTO });
    await waitFor(() => expect(sessionRow("sup1")!.textContent).toContain("CLI polish"));
    expect(sessionRow("sup1")!.querySelector("[data-testid=session-title]")!.classList.contains("truncate")).toBe(true);
    expect(sessionRow("sup1")!.querySelector(".supervisor-tag")).toBeNull();
    // Every session is run by brindle, so its row carries no brindle mark beside the status dot.
    expect(sessionRow("sup1")!.querySelector("[data-avatar=brindle]")).toBeNull();
    fireEvent.click(sessionRow("sup1")!);
    expect(navigate).toHaveBeenLastCalledWith({ screen: "session", root: "sup1", repo: REPO, agent: "sup1" });
    await act(async () => fireEvent.dblClick(sessionRow("sup1")!));
    expect(writeText).toHaveBeenCalledWith(goal.goal);
  });

  it.each(["rewound", "dismissed"])("omits a %s worker from the session sidebar", async (reason) => {
    const past = { ...worker.agents![0], status: reason === "rewound" ? "rewound" : "exited", dismissed_at: reason === "dismissed" ? 1 : null };
    const fresh = { ...worker.agents![0], id: "fresh" };
    mount({ workspaces: [root, { ...worker, agents: [past, fresh] }] }, { screen: "session", root: "sup1", repo: REPO });
    await waitFor(() => expect(agentRow("fresh")).toBeTruthy());
    expect(agentRow("w1")).toBeNull();
  });

  it("worker row role reads only the role, with the milestone, model and branch in the tooltip, and double-click copies its info", async () => {
    vi.useFakeTimers({ toFake: ["setTimeout", "clearTimeout"] });
    onTestFinished(() => { vi.useRealTimers(); });
    const writeText = vi.fn().mockResolvedValue(undefined);
    Object.defineProperty(navigator, "clipboard", { value: { writeText }, configurable: true });
    // Each worker carries the engine's job size and model name; none is read from its profile's id.
    const a = { ...worker.agents![0], profile: "developer-haiku", milestone: "Logo goes Home", weight: "light", model_display: "Claude Haiku" };
    const b = { ...a, id: "w2", milestone: undefined, profile: "developer-heavy", weight: "heavy", model_display: "Claude" };
    // The pipeline's reviewer is the developer's sibling (same parent), on a Codex model: no job size.
    const r = { ...a, id: "w3", mode: "review", profile: "codex", provider: "codex", model: "gpt-6-luna", weight: undefined, model_display: "GPT‑6 Luna", milestone: undefined };
    const g = { ...a, id: "w4", profile: "developer-codex-sol", provider: "codex", model: "gpt-6.1-sol", weight: "medium", model_display: "GPT‑6.1 Sol", milestone: undefined };
    const bare = { ...a, id: "w5", profile: "claude", weight: undefined, model_display: undefined, milestone: undefined };
    // Flush the initial snapshot and row effects before interacting with the copy handler.
    await act(async () => {
      mount({ workspaces: [root, { ...worker, agents: [a, r] }, { ...worker, id: "proj/other", name: "other", branch: "feat/other", agents: [b, g, bare] }] }, { screen: "session", root: "sup1", repo: REPO });
    });
    expect(agentRow("w1")).toBeTruthy();
    const role = (id: string) => within(agentRow(id)!).getByTestId("agent-role").dataset;
    expect(agentRow("w1")!.closest("li")!.contains(agentRow("w3"))).toBe(true);
    // Every row leads with its role (data-role), the model second; a sized worker keeps its job size in data-size and the title only.
    expect([role("w4").role, role("w4").size, role("w4").modelName]).toEqual(["developer", "medium", "GPT‑6.1 Sol"]);
    expect([role("w1").role, role("w1").size, role("w1").modelName]).toEqual(["developer", "light", "Claude Haiku"]);
    // The label's leading text is the role: its first node carries the same text as data-role, so a size rendered first fails.
    for (const id of ["w4", "w1"]) {
      const el = within(agentRow(id)!).getByTestId("agent-role");
      expect(el.firstChild?.textContent).toBe(el.dataset.role);
    }
    expect([role("w2").size, role("w2").modelName]).toEqual(["heavy", "Claude"]);
    expect(agentRow("w4")!.title).toContain("job size: medium");
    expect(within(agentRow("w4")!).getByTestId("agent-role").textContent).not.toContain("developer-codex-sol");
    expect([role("w3").size, role("w3").modelName]).toEqual([undefined, "GPT‑6 Luna"]);
    expect([role("w5").size, role("w5").modelName]).toEqual([undefined, undefined]);
    expect(agentRow("w1")!.title).toContain("Claude Haiku");
    expect(agentRow("w1")!.title).toContain("milestone: Logo goes Home");
    expect(agentRow("w3")!.title).toContain("gpt-6-luna");
    expect(agentRow("w2")!.querySelector("[data-testid=agent-title]")).toBeNull();
    await act(async () => {
      fireEvent.dblClick(agentRow("w1")!);
      await writeText.mock.results[0].value;
    });
    expect(writeText).toHaveBeenCalledWith("id: w1\nrole: developer\nprofile: developer-haiku\nbranch: feat/ls\nmilestone: Logo goes Home");
    expect(screen.getByRole("status")).toBeTruthy();
  });

  it("nests a reviewer only under the one worker of its own session in its workspace", () => {
    const agent = (id: string, mode: string, parent: string) => ({ ...worker.agents![0], id, mode, parent_id: parent });
    const ws = (agents: ReturnType<typeof agent>[]) => ({ ...worker, agents });
    const parentsIn = (workspaces: ReturnType<typeof ws>[], of: string) => {
      const found = new Map<string, string>();
      const walk = (n: NonNullable<ReturnType<typeof sessionTree>>) => n.children.forEach((c) => { found.set(c.agent.id, n.agent.id); walk(c); });
      walk(sessionTree(workspaces, "sup1")!);
      return found.get(of);
    };
    // Sharing the workspace with its supervisor, the sole worker still wins; another session's worker or a second worker leave it be.
    expect(parentsIn([ws([agent("sup1", "interactive", ""), agent("d", "assign", "sup1"), agent("r", "review", "sup1")])], "r")).toBe("d");
    // A reviewer already under its developer stays there beside a helper; with the developer gone, it stays under its parent.
    expect(parentsIn([ws([agent("sup1", "interactive", ""), agent("d", "assign", "sup1"), agent("h", "assign", "d"), agent("r", "review", "d")])], "r")).toBe("d");
    const gone = { ...agent("d", "assign", "sup1"), dismissed_at: 1 };
    const withGone = [ws([agent("sup1", "interactive", ""), gone, agent("r", "review", "d"), agent("h", "assign", "r")])];
    expect([parentsIn(withGone, "d"), parentsIn(withGone, "r"), parentsIn(withGone, "h")]).toEqual([undefined, "sup1", "r"]);
    expect(parentsIn([ws([agent("sup1", "interactive", ""), agent("x", "assign", "sup2"), agent("r", "review", "sup1")])], "r")).toBe("sup1");
    expect(parentsIn([ws([agent("sup1", "interactive", ""), agent("d", "assign", "sup1"), agent("e", "assign", "sup1"), agent("r", "review", "sup1")])], "r")).toBe("sup1");
  });

  it("new user sees no usage failure", async () => {
    const { daemon } = mount({});
    const reading = await screen.findByTestId("profile-usage");
    await waitFor(() => expect(daemon.requests.some((r) => r.path === "/usage")).toBe(true));
    expect(reading.textContent).not.toContain("unavailable");
  });

  it("marks the usage reading failed when the load really failed", async () => {
    mount({}, { screen: "new" }, (daemon) => (input, init) =>
      new URL(String(input)).pathname.endsWith("/usage") ? Promise.resolve(new Response("{}", { status: 500 })) : daemon.fetch(input, init));
    await waitFor(() => expect(screen.getByTestId("profile-usage").dataset.state).toBe("failed"));
  });

  it.each([
    { account: { signed_in: true, name: "Sam Rivera", email: "other@example.com" }, initials: "SR" },
    { account: { signed_in: true, name: "  ", email: "sam.rivera@example.com" }, initials: "S" },
    { account: { signed_in: true }, initials: "" },
    { account: { signed_in: false, name: "Sam Rivera", email: "sam@example.com" }, initials: "" },
  ])("renders the account identity fallback for $account", async ({ account, initials }) => {
    const { navigate, store } = mount({ account }, { screen: "account" });
    const button = screen.getByRole("button", { name: /^Open Account Usage/ });
    await waitFor(() => {
      expect(store.getState().account).toEqual(account);
      expect(button.firstElementChild!.textContent).toBe(initials);
      expect(Boolean(button.querySelector("svg"))).toBe(!initials);
      expect(button.firstElementChild!.className.includes("text-ink-3")).toBe(!account.signed_in);
      expect(button.firstElementChild!.className.includes("border-dashed")).toBe(!account.signed_in);
      expect(button.firstElementChild!.className.includes("bg-pass-soft")).toBe(account.signed_in);
    });
    expect(screen.getByRole("tablist", { name: "Settings" })).toBeTruthy();
    expect(screen.queryByRole("navigation", { name: "Sessions" })).toBeNull();
    if (initials) expect(screen.getAllByText(initials)).toHaveLength(2);
    fireEvent.click(button);
    expect(navigate).toHaveBeenLastCalledWith({ screen: "account", section: "usage", ask: expect.any(Number) });
  });

  it("lists every open session by repo with its agents nested in the CLI's rows, recent ones folded, and opens them", async () => {
    const { navigate, store } = mount({ workspaces: [root, { ...worker, agents: [...worker.agents!, child] }], inbox: [waiting] }, { screen: "session", root: "sup1", repo: REPO, agent: "w1" });
    expect(list().textContent).toContain("Loading");
    expect(within(screen.getByTestId("sidebar-foot")).getByRole("button", { name: /^Open Account Usage/ })).toBeTruthy();
    await waitFor(() => expect(agentRow("w1")).toBeTruthy());
    expect(screen.getByTestId("repo-proj")).toBeTruthy();
    // The session is its supervisor, with the workers directly beneath it.
    const session = screen.getByTestId("tree-session-sup1");
    expect(agentRow("sup1")).toBeNull();
    expect(session.contains(agentRow("w1"))).toBe(true);
    expect(agentRow("w1")!.closest("li")!.contains(agentRow("c1"))).toBe(true);
    // The rows read: a dot for the CLI's status, "id · role", the label; the branch is in the tooltip.
    expect(within(agentRow("w1")!).getByRole("img", { name: "code" })).toBeTruthy();
    for (const review_state of ["checks running", "waiting for checks", "checks waiting for room: 2 running"]) {
      act(() => store.dispatch({ type: "snapshot", workspaces: [root, { ...worker, review_state, agents: [...worker.agents!, child] }], inbox: [waiting] }));
      expect(within(agentRow("w1")!).getByTestId("agent-status").dataset.state).toBe("checks");
      expect(within(agentRow("w1")!).getByRole("img", { name: "checks" })).toBeTruthy();
    }
    expect(within(session).queryByTestId("needs-you")).toBeNull();
    expect(screen.queryByTestId("summary")).toBeNull();
    // The route's agent is the current one.
    expect(agentRow("w1")!.getAttribute("aria-current")).toBe("page");
    expect(sessionRow("sup1")!.getAttribute("aria-current")).toBeNull();
    // A paused session sits behind the group's collapsed "Paused · 1" row, at its foot.
    expect(sessionRow("sup0")).toBeNull();
    expect(screen.queryByText(/Recent/)).toBeNull();

    // Clicking opens the provider session on that agent (or a session on its supervisor).
    fireEvent.click(agentRow("c1")!);
    expect(navigate).toHaveBeenLastCalledWith({ screen: "session", root: "sup1", repo: REPO, agent: "c1" });
    fireEvent.click(screen.getByRole("button", { name: /Paused · 1/ }));
    fireEvent.click(sessionRow("sup0")!);
    expect(navigate).toHaveBeenLastCalledWith({ screen: "session", root: "sup0", repo: REPO, agent: "sup0" });
    fireEvent.click(screen.getByRole("button", { name: "New session" }));
    expect(navigate).toHaveBeenLastCalledWith({ screen: "new" });
  });

  it("folds a repo's paused sessions into one collapsed Paused · N row, remembered per viewer, and keeps the selected paused session listed", async () => {
    const { sync } = mount({ workspaces: [root, worker] }, { screen: "new" });
    await waitFor(() => expect(screen.getByTestId("repo-proj")).toBeTruthy());
    const toggle = () => screen.getByRole("button", { name: /Paused · 1/ });
    // Collapsed by default: the count shows, the paused session does not.
    expect(toggle().getAttribute("aria-expanded")).toBe("false");
    expect(sessionRow("sup0")).toBeNull();
    // Expanding shows it under the row, and the state is kept.
    fireEvent.click(toggle());
    expect(toggle().getAttribute("aria-expanded")).toBe("true");
    expect(sessionRow("sup0")).toBeTruthy();
    expect(JSON.parse(localStorage.getItem(PAUSED_KEY)!)).toEqual([REPO]);
    fireEvent.click(toggle());
    expect(sessionRow("sup0")).toBeNull();
    expect(JSON.parse(localStorage.getItem(PAUSED_KEY)!)).toEqual([]);
    sync.stop();
    cleanup();
    // The selected paused session stays listed, collapsed or not.
    const again = mount({ workspaces: [root, worker] }, { screen: "session", root: "sup0", repo: REPO, agent: "sup0" });
    await waitFor(() => expect(sessionRow("sup0")).toBeTruthy());
    expect(screen.getByRole("button", { name: /Paused · 1/ }).getAttribute("aria-expanded")).toBe("false");
    again.sync.stop();
  });

  it("moves with the keyboard: ↑ ↓ and Enter through the rows, ⌘1-9 to a session, ⌘N to a new one", async () => {
    const { navigate } = mount({ workspaces: [root, worker] }, { screen: "session", root: "sup1", repo: REPO, agent: "sup1" });
    await waitFor(() => expect(agentRow("w1")).toBeTruthy());
    // The row on screen (the session's) is where the keys start: down is its supervisor, then its worker.
    const reveal = vi.fn();
    agentRow("w1")!.scrollIntoView = reveal;
    fireEvent.keyDown(list(), { key: "ArrowDown" });
    fireEvent.keyDown(list(), { key: "ArrowDown" });
    expect(reveal).toHaveBeenCalled();
    fireEvent.keyDown(list(), { key: "Enter" });
    expect(navigate).toHaveBeenLastCalledWith({ screen: "session", root: "sup1", repo: REPO, agent: "w1" });
    fireEvent.keyDown(list(), { key: "k" });
    fireEvent.keyDown(list(), { key: "Enter" });
    expect(navigate).toHaveBeenLastCalledWith({ screen: "session", root: "sup1", repo: REPO, agent: "sup1" });
    fireEvent.keyDown(window, { key: "1", metaKey: true });
    expect(navigate).toHaveBeenLastCalledWith({ screen: "session", root: "sup1", repo: REPO, agent: "sup1" });
    navigate.mockClear();
    fireEvent.keyDown(window, { key: "2", metaKey: true }); // no second live session
    expect(navigate).not.toHaveBeenCalled();
    fireEvent.keyDown(window, { key: "n", ctrlKey: true });
    expect(navigate).toHaveBeenLastCalledWith({ screen: "new" });
  });

  it("takes the logo, a button labelled Home, to the Home screen", async () => {
    const { navigate } = mount({}, { screen: "session", root: "sup1", repo: REPO });
    fireEvent.click(screen.getByRole("button", { name: "Home" }));
    expect(navigate).toHaveBeenLastCalledWith({ screen: "new" });
  });

  it("leads with one Inbox · N entry at the very top, the only thing about attention in the sidebar, which opens the Inbox page", async () => {
    // A teammate's unread sign-off shows inside the Inbox only: neither counted nor named here.
    const signoff: InboxItemDTO = { kind: "signoff_progress", reason: "1 of 2 signed off", inbox_group: "from_team", doc: "d1", item_key: "signoffs:d1", read: false };
    const { daemon, navigate } = mount({ workspaces: [root, worker], inbox: [question, waiting, permission, signoff] }, { screen: "new" });
    await waitFor(() => expect(screen.getByTestId("inbox-badge").textContent).toBe("3"));
    const inbox = screen.getByRole("button", { name: "Inbox, 3 items need you" });
    // As C2b has it: the entry right under the logo, above the session's context, the handle and the tree.
    const side = screen.getByRole("complementary", { name: "Sidebar" });
    expect(side.compareDocumentPosition(inbox) & Node.DOCUMENT_POSITION_CONTAINED_BY).toBeTruthy();
    expect(inbox.compareDocumentPosition(screen.getByTestId("session-context")) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
    expect(screen.getByTestId("session-context").compareDocumentPosition(screen.getByTestId("split-handle")) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
    expect(screen.getByTestId("split-handle").compareDocumentPosition(screen.getByRole("navigation", { name: "Sessions" })) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
    // No needs-you section, cards, chips or badges anywhere else: the agent's row says what it does, in plain words.
    expect(screen.queryByTestId("context-needs")).toBeNull();
    expect(screen.queryByTestId("context-card")).toBeNull();
    expect(screen.queryAllByTestId("needs-you")).toHaveLength(0);
    await waitFor(() => expect(agentRow("w1")).toBeTruthy());
    fireEvent.click(inbox);
    expect(navigate).toHaveBeenLastCalledWith({ screen: "inbox" });
    daemon.data.inbox = [question, { kind: "shared_with_you", reason: "Shared with you", doc: "ad_fyi", share_role: "view", read: false }];
    daemon.publish("inbox.changed", {});
    await waitFor(() => expect(screen.getByTestId("inbox-badge").textContent).toBe("1"));
    expect(screen.getByRole("button", { name: "Inbox, 1 item needs you" })).toBe(inbox);
    daemon.data.inbox.push({ kind: "shared_with_you", reason: "Shared with you", doc: "ad_feedback", share_role: "comment" });
    daemon.publish("inbox.changed", {});
    await waitFor(() => expect(screen.getByTestId("inbox-badge").textContent).toBe("2"));
    // Nothing waiting: no pill at all.
    daemon.data.inbox = [];
    daemon.publish("message.queued", { agent_id: "sup1" });
    await waitFor(() => expect(screen.queryByTestId("inbox-badge")).toBeNull());
    expect(screen.getByRole("button", { name: "Inbox" })).toBe(inbox);
  });

  it("shows the session's change counts and toggles changes in the chat's place", async () => {
    sidebarChanges.shown = true;
    onTestFinished(() => {
      sidebarChanges.shown = false;
    });
    const onSession: Route = { screen: "session", root: "sup1", repo: REPO, agent: "w1" };
    const changed = {
      workspaces: [root, worker],
      sessionReview: { sup1: { ready: false, reasons: ["work in progress"], branch: "dev/ls", base: "main", diff: "" } },
      sessionBase: { sup1: { "src/a.ts": "old\ncontext\n" } },
      sessionFiles: { sup1: { "src/a.ts": "new\ncontext\n", "docs/readme.md": "hello\nworld\n" } },
    };
    const first = mount(changed, onSession);
    const row = () => within(screen.getByTestId("session-context")).getByTestId("changes-row");
    await waitFor(() => expect(within(row()).getByTestId("changes-count").textContent).toBe("2 files +3 −1"));
    expect(within(row()).getByText("+3")).toBeTruthy();
    expect(within(row()).getByText("−1")).toBeTruthy();
    expect(row().getAttribute("aria-pressed")).toBe("false");
    // Clicking puts the changes in the chat's place, on the agent shown.
    fireEvent.click(row());
    expect(first.navigate).toHaveBeenLastCalledWith({ screen: "session", root: "sup1", repo: REPO, agent: "w1", sheet: { kind: "changes" } });
    first.sync.stop();
    cleanup();

    // Shown: pressed, and clicking again takes them away.
    const second = mount(changed, { ...onSession, sheet: { kind: "changes" } });
    await waitFor(() => expect(row().getAttribute("aria-pressed")).toBe("true"));
    fireEvent.click(row());
    expect(second.navigate).toHaveBeenLastCalledWith({ screen: "session", root: "sup1", repo: REPO, agent: "w1", sheet: undefined });
    second.sync.stop();
  });

  it("keeps milestones on top of Sessions with the short goal and a persistent split", async () => {
    const credentials: InboxItemDTO = { kind: "credentials", reason: "credentials need attention", agent_id: "c1", workspace_id: "proj/feat-ls", detail: "claude auth login" };
    const { sync } = mount(
      { workspaces: [root, { ...worker, agents: [...worker.agents!, child] }], inbox: [permission, waiting, permissionInTerminal, credentials], goal: { ...structuredClone(goal), summary: "CLI polish" } },
      { screen: "session", root: "sup1", repo: REPO, agent: "sup1" },
    );
    const context = () => screen.getByTestId("session-context");
    // Completion stays visible alongside the phase; the milestone list carries the detail.
    await waitFor(() => expect(within(context()).getByTestId("goal-line").textContent).toContain("CLI polish"));
    expect(context().compareDocumentPosition(list()) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
    expect(within(context()).getByTestId("goal-count").textContent).toBe("1 of 2");
    const milestones = within(context()).getByRole("list", { name: "Milestones" });
    expect(milestones.textContent).toContain("Print JSON");
    expect(within(milestones).getAllByTestId("milestone").map((li) => li.dataset.state)).toEqual(["done", "now"]);
    expect(within(context()).getByRole("progressbar").getAttribute("aria-valuenow")).toBe("50");
    expect(screen.queryByTestId("connection")).toBeNull();
    expect(within(context()).queryByRole("button", { name: /Check milestone|Run checks/ })).toBeNull();
    expect(within(context()).queryByRole("switch")).toBeNull();
    // Nothing about a PR until the engine says the session is ready (the fake's never does here).
    expect(within(context()).queryByTestId("goal-review")).toBeNull();
    // Four things wait in this session; the context says nothing of them (the Inbox does), the entry counts them.
    expect(screen.getByTestId("inbox-badge").textContent).toBe("4");
    expect(within(context()).queryByTestId("context-needs")).toBeNull();
    expect(within(context()).queryByTestId("context-card")).toBeNull();
    expect(within(context()).queryByRole("group", { name: "Permission choices" })).toBeNull();
    expect(within(context()).queryByRole("button", { name: /Sign in/ })).toBeNull();

    // The split: the handle drags the context's height, and the keyboard moves it; both are kept for next time.
    const handle = screen.getByTestId("split-handle");
    const split = () => screen.getByTestId("session-context").style.getPropertyValue("--split");
    expect(split()).toBe("330px");
    fireEvent.mouseDown(handle, { clientY: 100 });
    fireEvent.mouseMove(window, { clientY: 160 });
    fireEvent.mouseUp(window);
    expect(split()).toBe("390px");
    expect(localStorage.getItem(SPLIT_KEY)).toBe("390");
    fireEvent.keyDown(handle, { key: "ArrowUp" });
    expect(split()).toBe("366px");
    expect(localStorage.getItem(SPLIT_KEY)).toBe("366");
    sync.stop();

    // Mounted again, the split is where it was left.
    cleanup();
    const again = mount({ workspaces: [root, worker] }, { screen: "session", root: "sup1", repo: REPO, agent: "sup1" });
    await waitFor(() => expect(split()).toBe("366px"));
    // A context with less to show ends short of its split: the handle takes hold where it is drawn, and
    // pulling it down never makes the split smaller.
    context().getBoundingClientRect = () => new DOMRect(0, 0, 332, 200);
    fireEvent.keyDown(screen.getByTestId("split-handle"), { key: "ArrowDown" });
    expect(split()).toBe("366px");
    fireEvent.keyDown(screen.getByTestId("split-handle"), { key: "ArrowUp" });
    expect(split()).toBe("176px");
    again.sync.stop();
  });

  it("renames a session from its context title, then lists it by that name in its row and context; an empty name goes back to the goal", async () => {
    let refuse = true;
    const { daemon } = mount({ workspaces: [root, worker], goal: structuredClone(goal) }, { screen: "session", root: "sup1", repo: REPO, agent: "sup1" }, (d) => (input, init) =>
      refuse && String(input).endsWith("/rename") ? Promise.resolve(new Response(JSON.stringify({ error: { code: "invalid", message: "nope" } }), { status: 400 })) : d.fetch(input, init),
    );
    await waitFor(() => expect(sessionRow("sup1")).toBeTruthy());
    const rename = async (name: string) => {
      fireEvent.click(await screen.findByRole("button", { name: "Rename session" }));
      const input = screen.getByLabelText("Session name");
      fireEvent.change(input, { target: { value: name } });
      fireEvent.keyDown(input, { key: "Enter" });
    };
    // A refused rename keeps the editor and what was typed, and says so.
    await rename("  Login fix ");
    await screen.findByRole("alert");
    expect((screen.getByLabelText("Session name") as HTMLInputElement).value).toBe("  Login fix ");
    expect(sessionRow("sup1")!.textContent).toContain("Ship ls --json");
    refuse = false;
    fireEvent.keyDown(screen.getByLabelText("Session name"), { key: "Enter" });
    await waitFor(() => expect(sessionRow("sup1")!.textContent).toContain("Login fix"));
    expect(screen.queryByRole("alert")).toBeNull();
    expect(daemon.requests).toContainEqual(expect.objectContaining({ method: "POST", path: "/sessions/sup1/rename", body: { name: "  Login fix " } }));
    expect(screen.getByTestId("session-context").textContent).toContain("Login fix");
    await rename("");
    await waitFor(() => expect(sessionRow("sup1")!.textContent).toContain("Ship ls --json"));
  });

  it("closes a session from its row's close, shown on hover or focus: one click, nothing asked, the row just goes", async () => {
    const { daemon, navigate } = mount({ workspaces: [root, worker], goal: structuredClone(goal) }, { screen: "session", root: "sup1", repo: REPO, agent: "sup1" });
    await waitFor(() => expect(sessionRow("sup1")).toBeTruthy());
    // The quiet ✕, a button the keyboard reaches.
    const close = screen.getByRole("button", { name: "Close session sup1" });
    expect(close.className).toContain("group-hover:opacity-100");
    expect(close.className).toContain("focus-visible:opacity-100");
    fireEvent.click(close);
    // The row goes at once; the session on screen moves on (no other live session: the Inbox).
    expect(screen.queryByTestId("tree-session-sup1")).toBeNull();
    expect(navigate).toHaveBeenLastCalledWith({ screen: "inbox" });
    await waitFor(() => expect(daemon.requests).toContainEqual(expect.objectContaining({ method: "POST", path: "/sessions/sup1/close" })));
    expect(screen.queryByRole("dialog")).toBeNull();
  });

  it("says a session is through on its row, its goal Done, or no goal and nothing at work; clicking that opens it, and only the close closes it", async () => {
    const idle: SessionDTO = { ...live, id: "sup2", goal: null };
    const resting = { ...root, id: "proj/rest", agents: [{ ...root.agents![0], id: "sup2" }] };
    const { daemon, navigate, sync } = mount({ workspaces: [root, worker, resting], sessions: [live, idle], goal: { ...structuredClone(goal), goal_phase: "done" } });
    const state = (id: string) => within(screen.getByTestId(`tree-session-${id}`)).getByTestId("session-status");
    await waitFor(() => expect([state("sup1").dataset.state, state("sup2").dataset.state]).toEqual(["done", "done"]));
    fireEvent.click(state("sup2"));
    expect(navigate).toHaveBeenLastCalledWith(expect.objectContaining({ screen: "session", root: "sup2" }));
    expect(screen.getByTestId("tree-session-sup2")).toBeTruthy();
    fireEvent.click(screen.getByTestId("session-close-sup2"));
    expect(screen.queryByTestId("tree-session-sup2")).toBeNull();
    await waitFor(() => expect(daemon.requests).toContainEqual(expect.objectContaining({ method: "POST", path: "/sessions/sup2/close" })));
    sync.stop();
    cleanup();

    // A paused session closes from its row under the open Paused group.
    localStorage.setItem(PAUSED_KEY, JSON.stringify([REPO]));
    const again = mount({ workspaces: [root, worker], goal: { ...structuredClone(goal), root_id: "sup0", goal_phase: "done" } });
    fireEvent.click(await screen.findByTestId("session-close-sup0"));
    expect(sessionRow("sup0")).toBeNull();
    await waitFor(() => expect(again.daemon.requests).toContainEqual(expect.objectContaining({ method: "POST", path: "/sessions/sup0/close" })));
    again.sync.stop();
  });

  it("looks a closed parent up again with the next snapshot when the lookup failed", async () => {
    let failed = 0;
    const { daemon } = mount(
      { workspaces: [root, { ...worker, agents: [child] }], closed: [worker.agents![0]] },
      { screen: "new" },
      (daemon) => (input, init) => {
        if (String(input).endsWith("/agents/w1") && failed++ === 0) return Promise.reject(new TypeError("connection refused"));
        return daemon.fetch(input, init);
      },
    );
    await waitFor(() => expect(failed).toBe(1));
    expect(agentRow("c1")).toBeNull();
    daemon.publish("agent.result", { agent_id: "c1" }); // any event the store can't patch: a fresh snapshot
    await waitFor(() => expect(agentRow("c1")).toBeTruthy());
    expect(failed).toBe(2);
  });
});

it.each([
  ["the session's root", { id: "s1", role: "developer", mode: "worker" }, "supervisor"],
  ["a renamed built-in", { id: "w1", role: "reviewer", mode: "worker" }, "reviewer"],
  ["a profile the engine can't name", { id: "w1", role: null, mode: "review" }, "reviewer"],
])("%s reads as its role", (_, agent, role) => {
  expect(roleOf(agent, "s1")).toBe(role);
});
