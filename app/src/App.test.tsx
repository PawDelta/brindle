import { connectDaemon, renderApp, trackedSync as startSync } from "./test/harness";
import { act, cleanup, fireEvent, screen, waitFor, within } from "@testing-library/react";
import * as shell from "@tauri-apps/api/core";
import { deepLinkRoute } from "./lib/deeplink";
import { afterEach, beforeEach, describe, expect, it, onTestFinished, vi } from "vitest";
import { openWalkthrough } from "./components/Walkthrough";
import App, { landing } from "./App";
import { startupStep } from "./api/startup";
import type { WebSocketFactory } from "./api/events";
import type { GoalDTO, SessionDTO } from "./api/schema";
import { LAST_SESSION_KEY } from "./routes";
import { ONBOARDED_KEY } from "./api/providers";
import { createAppStore, initialState } from "./store/store";
import { threadKey } from "./store/chat";
import { PLAN_EVENTS_SETTLE_MS } from "./store/libraryReader";
import { DaemonClient, DaemonError } from "./api/client";
import { BASE_URL, FakeDaemon, TOKEN, flush, freshProviders } from "./test/fakeDaemon";
import { REPO, question, root, windowOf, worker } from "./test/fixtures";

vi.mock("./components/PtyTerminal", () => import("./test/panes"));
vi.mock("@tauri-apps/api/core", { spy: true });
vi.mock("./api/startup", { spy: true });

beforeEach(() => localStorage.clear());
afterEach(() => {
  cleanup();
  vi.useRealTimers();
});

/* The app as the shell shows it: its panes through pty views (stand-ins here). */


const goal: GoalDTO = {
  root_id: "sup1",
  enabled: false,
  goal: "Ship the Goal screen",
  state: "running",
  progress: 0,
  milestones: [{ id: 1, position: 1, title: "Client wired", detail: "The typed client covers every v1 route.", status: "passed", check_cmd: "npm test" }],
};
const session: SessionDTO = {
  id: "sup1",
  workspace_id: "proj",
  profile: "supervisor",
  status: "idle",
  mode: "interactive",
  created_at: Date.now() / 1000 - 600,
  goal: "Ship ls --json",
};
/* Paused: its root agent is in no snapshot, so only the sessions feed knows its repo. */
const paused: SessionDTO = { ...session, id: "sup0", status: "paused", status_since: Date.now() / 1000 - 3600, goal: "Refactor the cache" };

const nav = () => screen.getByRole("complementary", { name: "Sidebar" });
const link = (name: string | RegExp) => within(nav()).getByRole("button", { name });
const treeAgent = (id: string) => nav().querySelector<HTMLButtonElement>(`button[data-tree-agent="${id}"]`)!;
const treeSession = (id: string) => nav().querySelector<HTMLButtonElement>(`button[data-tree-session="${id}"]`)!;
/* The session's pane is held back (the engine is still bringing sessions back): its calm card, no terminal. */
const paneWaits = () => screen.queryByTestId("state-card")?.dataset.kind === "returning" && !screen.queryByTestId("terminal");

describe("App", () => {
  beforeEach(() => localStorage.setItem(ONBOARDED_KEY, "1"));
  it("opens a related local plan from an Inbox question in its plan reader", async () => {
    const visual = {
      id: "v_rotation", session: "sup_rotation", title: "Certificate rotation", by: "supervisor",
      kind: "plan" as const, rev: 1, kept: false, unread: false, created_at: 1,
    };
    const passage = "Rotate the staging issuer first.";
    const plan = {
      id: visual.id, session: visual.session, title: visual.title, rev: visual.rev, state: "open" as const,
      markdown: passage, lede: passage, sections: [], decisions: [], split: [], queued: 0, created_at: 1,
    };
    const daemon = new FakeDaemon({ repos: [{ repo_root: REPO, name: "proj" }], workspaces: [root], sessions: [session],
      inbox: [{ ...question, detail: "How should we rotate certificates?", related: [{
        kind: "plan", title: visual.title, snippet: "Staging rotation", target: { kind: "local_plan", id: visual.id, repo: REPO },
      }] }] });
    daemon.seedLive(plan.id, { lede: passage }, { plan });
    const { client, store, sync } = connectDaemon(daemon);
    vi.spyOn(client, "visuals").mockImplementation(async (session) => session === visual.session ? [visual] : []);
    renderApp(<App store={store} client={client} refresh={sync.refresh} initialRoute={{ screen: "inbox" }} />);

    fireEvent.click(await screen.findByRole("button", { name: /Certificate rotation/ }));

    const reader = await screen.findByTestId("plan-reader");
    expect(await within(reader).findByText(passage)).toBeTruthy();
  });

  it.each(["external", "worker", "closed"])("returns from an approved plan (%s)", async (entry) => {
    const visual = { id: "v_approved", session: entry === "closed" ? "gone" : session.id, title: "Rotation", by: "supervisor",
      kind: "plan" as const, rev: 1, kept: false, unread: false, created_at: 1 };
    const daemon = new FakeDaemon({ repos: [{ repo_root: REPO, name: "proj" }], workspaces: [root, worker], sessions: [session], inbox: [question] });
    const { client, store, sync } = connectDaemon(daemon);
    vi.spyOn(client, "visuals").mockResolvedValue([visual]);
    vi.spyOn(client, "plan").mockResolvedValue({
      id: visual.id, session: visual.session, title: visual.title, rev: 1, state: "approved",
      markdown: "", lede: "", sections: [{ id: "context", title: "Context", markdown: "Rotate keys" }],
      decisions: [], split: [], queued: 0, created_at: 1,
    });
    renderApp(<App store={store} client={client} refresh={sync.refresh}
      initialRoute={entry === "worker"
        ? { screen: "session", root: session.id, agent: "w1", repo: REPO, sheet: { kind: "visual", id: visual.id } }
        : { screen: "shared-design", doc: visual.id, localPlan: true, repo: REPO }} />);
    fireEvent.click(await screen.findByRole("button", { name: /back to the session/i }));
    expect(screen.queryByTestId("plan-reader")).toBeNull();
    if (entry === "closed") expect(await screen.findByTestId("inbox-queue")).toBeTruthy();
    else expect((await screen.findByTestId("terminal")).textContent).toBe(entry === "worker" ? "w1" : session.id);
  });

  it.each([
    ["not shared", 403, "forbidden"],
    ["deleted", 404, "not_found"],
  ] as const)("returns to an unanswered work request when its plan is %s", async (_reason, status, code) => {
    const request = { request: "wr_1", title: "Read the implementation plan", state: "submitted", kind: "work" as const,
      from: { kind: "person" as const, sub: "u_maya" }, to: { sub: "u_me" }, about: { plan: "doc_plan" } };
    const state = { on: true, link: "live" as const, org: "org_a", me: { sub: "u_me" }, conversations: [] };
    const daemon = new FakeDaemon({ chat: { state, messages: {}, threads: {}, pending: [], members: {}, people: [], requests: [request] },
      libraryDocs: status === 404 ? [{ doc_id: "doc_plan", title: "Implementation plan" }] : [] });
    const { client, store, sync } = connectDaemon(daemon);
    const refused = new DaemonError(code, "Library read refused", status);
    if (status === 404) vi.spyOn(client, "sharedDesign").mockRejectedValue(refused);
    else vi.spyOn(client, "doc").mockRejectedValue(refused);
    renderApp(<App store={store} client={client} refresh={sync.refresh} initialRoute={{ screen: "chat-request", request: request.request }} />);

    const card = await screen.findByTestId("work-request");
    fireEvent.click(within(card).getByRole("button", { name: "View the plan" }));
    await waitFor(() => expect(document.querySelector('[data-state="plan-unavailable"][role="status"]')).toBeTruthy());
    fireEvent.click(screen.getByTestId("visual-back"));

    const returned = within(await screen.findByTestId("work-request-page"));
    expect(await returned.findByRole("button", { name: "Accept" })).toBeTruthy();
    expect(returned.getByRole("button", { name: "Decline" })).toBeTruthy();
    expect(daemon.requests.some(({ method, path }) => method === "POST" && path.endsWith("/act"))).toBe(false);
  });

  it.each(["live", "unavailable"] as const)("reaches a team's channels from New session with no project yet, its server %s", async (link) => {
    const state = { on: true, link, org: "org_a", me: { sub: "u_me" },
      conversations: [{ conv: "c_general", type: "channel" as const, name: "general", visibility: "open" as const }] };
    const daemon = new FakeDaemon({ repos: [], sessions: [], workspaces: [],
      chat: { state, messages: {}, threads: {}, pending: [], members: {}, people: [], requests: [] } });
    const { client, store, sync } = connectDaemon(daemon);
    renderApp(<App store={store} client={client} refresh={sync.refresh} initialRoute={{ screen: "new" }} />);

    // The first page is up only once the app knows there is no project.
    await screen.findByRole("region", { name: "Welcome" });
    fireEvent.click(await within(nav()).findByRole("button", { name: /^Chat/ }));
    // By role: the lists stay mounted while hidden, and only the one shown counts.
    expect(within(screen.getByRole("list", { name: "Channels" })).getByRole("button", { name: /general/ })).toBeTruthy();
    // The page is laid out for the sidebar beside it, not for the slim rail.
    expect(document.querySelector(".page-card")).toBeTruthy();
  });

  /* The reader reads and asks in the plan's project from either entry point. */
  const OTHER = "/home/me/other";
  it.each([
    { entry: "Inbox before repos load", route: { screen: "inbox" }, holdRepos: true, sessionLinked: false },
    { entry: "Inbox with an unfiled session plan before repos load", route: { screen: "inbox" }, holdRepos: true, sessionLinked: true },
    { entry: "Inbox after repos load", route: { screen: "inbox" }, holdRepos: false, sessionLinked: false },
    { entry: "Library", route: { screen: "knowledge", view: "docs", repo: OTHER, doc: "lib-1", design: true }, holdRepos: false, sessionLinked: false },
  ] as const)("opens a shared plan from $entry and keeps questions in its project", async ({ route, holdRepos, sessionLinked }) => {
    const fromInbox = route.screen === "inbox";
    const primary = { repo_root: REPO, name: "proj" };
    const other = { repo_root: OTHER, name: "other" };
    const scope = { kind: "user", id: "bo" };
    const daemon = new FakeDaemon({
      repos: [primary, other],
      sessions: [sessionLinked ? { ...session, workspace_id: "other" } : session],
      workspaces: [sessionLinked ? { ...root, id: "other", name: "other", path: OTHER } : root],
      inbox: fromInbox ? [{ kind: "review_requested", reason: "Review requested", detail: "Workers", doc: "lib-1", request_id: "p1", root_id: sessionLinked ? session.id : undefined }] : [],
      libraryDocs: [{ doc_id: "lib-1", title: "Workers", kind: "design", design: sessionLinked ? undefined : { folder: { scope, id: "other-plans" } } }],
    });
    const plan = { id: "lib-1", session: "", title: "Workers", rev: 1, state: "open" as const, markdown: "", lede: "Workers run here.", sections: [], decisions: [], split: [], queued: 0, created_at: 1 };
    daemon.seedLive("lib-1", { lede: "Workers run here." }, { plan, me: "Bo", author: "Ann" });
    let releaseRepos!: () => void;
    const reposReady = new Promise<void>((resolve) => { releaseRepos = resolve; });
    const { client, store, sync } = connectDaemon(daemon, new DaemonClient({
      baseUrl: BASE_URL, token: TOKEN, connect: daemon.connect,
      fetch: async (input, init) => {
        const path = new URL(String(input)).pathname;
        if (holdRepos && path === "/v1/repos") await reposReady;
        if (path === "/v1/library/folders") {
          return Response.json({ scopes: [{ scope, folders: [{ id: "other-plans", name: "Plans", repo: OTHER, visibility: "private" }] }] });
        }
        return daemon.fetch(input, init);
      },
    }));
    renderApp(<App store={store} client={client} refresh={sync.refresh} initialRoute={route} />);
    if (fromInbox) {
      const card = await screen.findByTestId("inbox-row");
      if (!holdRepos) await waitFor(() => expect(treeSession("sup1")).toBeTruthy());
      if (!card.dataset.open) fireEvent.click(within(card).getByTestId("row-summary"));
      expect(within(card).queryByText("Workers run here.")).toBeNull();
      fireEvent.click(within(card).getByRole("button", { name: /^Open plan/ }));
    }
    if (sessionLinked) await act(async () => releaseRepos());
    // The Inbox it was opened from stays mounted, hidden, with its own copy of the words.
    const reader = await screen.findByTestId("shared-design-reader");
    const words = (await within(reader).findByText("Workers run here.")).firstChild!;
    if (!sessionLinked) await act(async () => releaseRepos());
    if (fromInbox) {
      expect(reader.classList.contains("w-full")).toBe(true);
      expect(screen.queryByRole("complementary", { name: "Sidebar" })).toBeNull();
    } else {
      expect(screen.getByRole("region", { name: "Library" })).toBeTruthy();
    }
    const reads = daemon.requests.filter((r) => r.path === "/shared-designs/lib-1");
    expect(reads.length).toBeGreaterThan(0);
    expect(reads.every((r) => r.query.repo === OTHER)).toBe(true);
    const range = document.createRange();
    range.setStart(words, 0);
    range.setEnd(words, 7);
    window.getSelection()!.removeAllRanges();
    window.getSelection()!.addRange(range);
    fireEvent.mouseUp(screen.getByTestId("plan-doc"));
    fireEvent.click(screen.getByRole("toolbar", { name: "For the highlighted text" }).querySelector<HTMLElement>('[data-action="comment"]')!);
    fireEvent.change(within(screen.getByTestId("thread-draft")).getByRole("textbox"), { target: { value: "@brindle Which machine?" } });
    if (sessionLinked) {
      await waitFor(() => expect(daemon.open.length).toBeGreaterThan(0));
      const sessionReads = () => daemon.requests.filter((r) => r.path === "/sessions" && r.query.repo === OTHER).length;
      const readsBeforeClose = sessionReads();
      await act(async () => {
        await client.closeSession(session.id);
        daemon.publish("agent.closed", { repo_root: OTHER, root_id: session.id, agent_id: session.id });
        await sync.idle();
      });
      await waitFor(() => expect(sessionReads()).toBeGreaterThan(readsBeforeClose));
      expect(screen.getByTestId("shared-design-reader")).toBe(reader);
      expect(within(screen.getByTestId("thread-draft")).getByRole("textbox")).toHaveProperty("value", "@brindle Which machine?");
      expect(daemon.requests.filter((r) => r.path === "/shared-designs/lib-1").every((r) => r.query.repo === OTHER)).toBe(true);
    }
    await act(async () => fireEvent.submit(screen.getByTestId("thread-draft")));
    const asked = daemon.requests.find((r) => r.method === "POST" && r.path === "/shared-designs/lib-1/comments");
    expect(asked?.body).toMatchObject({ question: true, repo: OTHER });
    if (fromInbox) {
      fireEvent.click(within(reader).getByTestId("visual-back"));
      await screen.findByTestId("inbox-queue");
      expect(screen.queryByTestId("shared-design-reader")).toBeNull();
      expect(nav()).toBeTruthy();
    }
    sync.stop();
  });
  it("keeps recovery visible in the session row and header until it succeeds or fails", async () => {
    const daemon = new FakeDaemon({ repos: [{ repo_root: REPO, name: "proj" }], sessions: [{ ...session, status: "paused" }], workspaces: [], inbox: [{ ...question, kind: "failed", agent_id: "sup1", root_id: "sup1" }], preflight: { claude: [{ id: "trust", kind: "trust", label: "Trust folder", done: false }] } });
    const { client, store, sync } = connectDaemon(daemon);
    renderApp(<App store={store} client={client} refresh={sync.refresh} initialRoute={{ screen: "session", root: "sup1", repo: REPO }} />);
    const states = () => screen.getAllByTestId("session-status").map((el) => el.getAttribute("data-state"));
    // Paused, the row's group says it: the word is the header's.
    await waitFor(() => expect(states()).toEqual(["paused"]));
    const startControls = () => document.querySelectorAll('[data-session-start="sup1"]');
    fireEvent.click(screen.getByTestId("session-bar").querySelector<HTMLButtonElement>('[data-session-start="sup1"]')!);
    await screen.findByTestId("preflight");
    daemon.data.sessions = [{ ...session, status: "resuming" }];
    daemon.data.workspaces = [root, worker];
    daemon.publish("agent.status", { repo_root: REPO, agent_id: "sup1", payload: { status: "starting" } });
    await waitFor(() => expect(states()).toEqual(["resuming", "resuming"]));
    const row = screen.getByTestId("tree-session-sup1");
    expect(screen.queryByTestId("paused-toggle-proj")).toBeNull();
    expect(row.querySelector('[data-testid="session-mark"][data-state="resuming"]')).toBeTruthy();
    expect(row.querySelector('[data-testid="session-close-sup1"]')).toBeNull();
    const headerStatus = within(screen.getByTestId("session-bar")).getByTestId("session-status");
    expect(within(headerStatus).getByRole("img")).toBeTruthy();
    expect(screen.getByTestId("state-card").getAttribute("data-kind")).toBe("returning");
    expect(startControls()).toHaveLength(0);
    expect(screen.queryByTestId("agent-menu")).toBeNull();
    await waitFor(() => expect(treeAgent("w1")).toBeTruthy());
    fireEvent.click(treeAgent("w1"));
    expect(screen.getByTestId("state-card").getAttribute("data-kind")).toBe("returning");
    expect(startControls()).toHaveLength(0);
    expect(screen.queryByTestId("agent-menu")).toBeNull();
    fireEvent.click(screen.getByTestId("inbox-link"));
    await screen.findAllByTestId("inbox-row");
    expect(startControls()).toHaveLength(0);
    fireEvent.click(treeSession("sup1"));
    await waitFor(() => expect(states()).toEqual(["resuming", "resuming"]));
    daemon.data.sessions = [{ ...session, status: "paused" }];
    daemon.data.workspaces = [];
    daemon.publish("agent.status", { repo_root: REPO, agent_id: "sup1", payload: { status: "paused" } });
    await waitFor(() => expect(states()).toEqual(["paused"]));
    expect(startControls().length).toBeGreaterThan(0);
    daemon.data.sessions = [session];
    daemon.data.workspaces = [root];
    daemon.publish("agent.status", { repo_root: REPO, agent_id: "sup1", payload: { status: "idle" } });
    // At rest the row has no word: only the header says it.
    await waitFor(() => expect(states()).toEqual(["idle"]));
    expect(screen.getByTestId("tree-session-sup1").querySelector('[data-testid="session-mark"][data-state="idle"]')).toBeTruthy();
  });
  it("startup steps are timed", async () => {
    const native = vi.spyOn(shell, "isTauri").mockReturnValue(true);
    const invoke = vi.spyOn(shell, "invoke").mockResolvedValue(undefined);
    const daemon = new FakeDaemon({ repos: [{ repo_root: REPO, name: "proj" }], sessions: [session], workspaces: [root] });
    const { client, store, sync } = connectDaemon(daemon);
    try {
      renderApp(<App store={store} client={client} refresh={sync.refresh} />);
      await screen.findByTestId("terminal");
      await waitFor(() => {
        const steps = invoke.mock.calls.filter(([command]) => command === "app_startup_step").map(([, args]) => (args as { step: string }).step);
        expect(steps).toEqual(expect.arrayContaining(["meta", "snapshot", "sessions_feed", "shell_painted", "panes_ready"]));
      });
    } finally { sync.stop(); native.mockRestore(); invoke.mockRestore(); }
  });
  it("a sync read superseded by the gate's snapshot is read again, so the inbox still syncs without another event", async () => {
    const daemon = new FakeDaemon({ repos: [{ repo_root: REPO, name: "proj" }], sessions: [session], workspaces: [root] });
    const client = daemon.client();
    const store = createAppStore();
    // The sync's first inbox read is still out when the gate (daemon not recovering) applies its own snapshot.
    const read = client.inbox.bind(client);
    let finish!: () => void;
    vi.spyOn(client, "inbox").mockImplementationOnce(() => new Promise((ok) => { finish = () => void read().then(ok); }));
    const sync = startSync({ client, store, connect: daemon.connect });
    renderApp(<App store={store} client={client} refresh={sync.refresh} initialRoute={{ screen: "session", root: "sup1", repo: REPO }} />);
    await screen.findByTestId("terminal");
    expect(store.getState().synced).toBe(false);
    await act(async () => { finish(); await flush(); await sync.idle(); });
    expect(store.getState().synced).toBe(true);
  });
  it.each([windowOf("new"), null])("a gate read that a later sync read overtook doesn't put its older rows over the newer ones (newer window: %s)", async (newer) => {
    const daemon = new FakeDaemon({ repos: [{ repo_root: REPO, name: "proj" }], sessions: [session], workspaces: [root] });
    const client = daemon.client();
    const store = createAppStore();
    const read = client.snapshot.bind(client);
    let finishGate: ((rows: typeof daemon.data.workspaces) => void) | undefined;
    // Sync's first read, then the gate's (slow), then a sync refresh begun after it that answers first; later reads are slow.
    vi.spyOn(client, "snapshot").mockImplementationOnce(read).mockImplementationOnce(() => new Promise((ok) => { finishGate = ok; }))
      .mockImplementationOnce(read).mockReturnValue(new Promise(() => {}));
    const sync = startSync({ client, store, connect: daemon.connect });
    renderApp(<App store={store} client={client} refresh={sync.refresh} initialRoute={{ screen: "session", root: "sup1", repo: REPO }} />);
    await waitFor(() => expect(finishGate).toBeDefined());
    daemon.data.workspaces = [{ ...root, agents: root.agents?.map((a) => ({ ...a, window: newer })) }];
    await act(async () => { await sync.refresh(); });
    await act(async () => { finishGate!([{ ...root, agents: root.agents?.map((a) => ({ ...a, window: windowOf("old") })) }]); await flush(); });
    expect(store.getState().workspaces[0].agents?.[0].window).toBe(newer);
    // The rows the store kept decide whether the pane may show, not the older ones it turned down.
    expect(paneWaits()).toBe(newer === null);
  });

  it("shows the app at once while sessions come back; only the pane waits until they are ready", async () => {
    vi.useFakeTimers();
    const daemon = new FakeDaemon({ repos: [{ repo_root: REPO, name: "proj" }], sessions: [session], workspaces: [root] });
    const { client, store, sync } = connectDaemon(daemon);
    let resuming = true;
    const meta = client.meta.bind(client);
    const metadata = vi.spyOn(client, "meta").mockImplementation(async () => ({ ...await meta(), resuming }));
    daemon.data.workspaces = [{ ...root, agents: root.agents?.map((a) => ({ ...a, window: null })) }];
    renderApp(<App store={store} client={client} refresh={sync.refresh} />);
    await act(async () => { await vi.advanceTimersByTimeAsync(100); });
    // No "Starting" in front of it all: the sidebar and the session are there, the pane says it's coming.
    expect(screen.queryByTestId("starting")).toBeNull();
    expect(screen.getByRole("complementary", { name: "Sidebar" })).toBeTruthy();
    expect(paneWaits()).toBe(true);
    resuming = false;
    await act(async () => { await vi.advanceTimersByTimeAsync(1000); });
    expect(paneWaits()).toBe(true);
    daemon.data.workspaces = [root, { ...worker, agents: worker.agents?.map((a) => ({ ...a, provider: "subagent", window: null })) }];
    let resolve!: (rows: Awaited<ReturnType<typeof client.snapshot>>) => void;
    vi.spyOn(client, "snapshot").mockReturnValueOnce(new Promise((ok) => { resolve = ok; }));
    await act(async () => { await vi.advanceTimersByTimeAsync(500); });
    // Reopening restores the connection string, but the old read stays stale.
    await act(async () => {
      store.dispatch({ type: "connection", state: "closed" });
      store.dispatch({ type: "connection", state: "open" });
      resuming = true;
      resolve([root]);
    });
    expect(paneWaits()).toBe(true);
    await act(async () => { await vi.advanceTimersByTimeAsync(1000); });
    expect(paneWaits()).toBe(true);
    // Recovery starts after an apparently ready check, before releasing the gate.
    metadata.mockImplementationOnce(async () => ({ ...await meta(), resuming: false }));
    await act(async () => { await vi.advanceTimersByTimeAsync(1000); });
    expect(paneWaits()).toBe(true);
    resuming = false;
    await act(async () => { await vi.advanceTimersByTimeAsync(1000); });
    expect(paneWaits()).toBe(false);
    expect(screen.getByTestId("terminal").textContent).toBe("sup1");
    // A blip of the same daemon leaves the pane be: no flash of "Bringing … back".
    daemon.drop();
    await act(async () => { await vi.advanceTimersByTimeAsync(1000); });
    expect(paneWaits()).toBe(false);
    expect(screen.getByTestId("terminal").textContent).toBe("sup1");
  });

  it.each(["running", "resuming", "no window", "recovered"])("a reopen onto a running daemon releases only ready panes from the first snapshot (%s)", async (state) => {
    const daemon = new FakeDaemon({ repos: [{ repo_root: REPO, name: "proj" }], sessions: [session], workspaces: [root] });
    const client = daemon.client();
    const meta = client.meta.bind(client);
    vi.spyOn(client, "meta").mockImplementation(async () => ({ ...await meta(), resuming: state === "resuming", recovered_at: state === "recovered" ? client.createdAt - 1 : undefined }));
    const rows = state === "no window" ? [{ ...root, agents: root.agents?.map((a) => ({ ...a, window: null })) }] : [root];
    vi.spyOn(client, "snapshot").mockResolvedValueOnce(rows).mockReturnValue(new Promise(() => {}));
    vi.spyOn(client, "inbox").mockReturnValue(new Promise(() => {}));
    const store = createAppStore({ ...initialState, workspaces: [{ ...root, agents: root.agents?.map((a) => ({ ...a, window: windowOf("old") })) }] });
    const refresh = () => Promise.all([client.snapshot(), client.inbox()]).then(() => {});
    renderApp(<App store={store} client={client} refresh={refresh} initialRoute={{ screen: "session", root: "sup1", repo: REPO }} />);
    await screen.findByRole("complementary", { name: "Sidebar" });
    await act(async () => { await flush(); });
    if (state === "resuming" || state === "no window") {
      await waitFor(() => expect(paneWaits()).toBe(true));
    } else {
      await screen.findByTestId("terminal");
      expect(store.getState().workspaces).toEqual([root]);
      expect(store.getState().synced).toBe(false);
    }
  });

  it.each(["agent.closed", "rewound"])("discards the gate snapshot when %s arrives during its read", async (kind) => {
    const daemon = new FakeDaemon({ repos: [{ repo_root: REPO, name: "proj" }], sessions: [session], workspaces: [root, worker] });
    const { client, store, sync } = connectDaemon(daemon);
    await sync.idle();
    await flush();
    await sync.idle();
    let finish!: (rows: typeof daemon.data.workspaces) => void;
    const snapshot = vi.spyOn(client, "snapshot").mockImplementationOnce(() => new Promise((ok) => { finish = ok; })).mockRejectedValue(new Error("offline"));
    renderApp(<App store={store} client={client} refresh={sync.refresh} initialRoute={{ screen: "session", root: "sup1", repo: REPO }} />);
    await waitFor(() => expect(snapshot).toHaveBeenCalledTimes(1));
    await act(async () => {
      daemon.publish(kind === "rewound" ? "agent.status" : kind, { repo_root: REPO, agent_id: "w1", payload: { status: "rewound" } });
      await flush();
      await sync.idle();
      finish([root, worker]);
      await flush();
    });
    expect(store.getState().pastWorkers).toContain("w1");
    expect(store.getState().workspaces.flatMap((ws) => ws.agents ?? []).some((a) => a.id === "w1")).toBe(false);
    expect(paneWaits()).toBe(true);
  });

  it.each(["prioritize a pending session", "a snapshot still in flight", "events keeping the store stale", "its worker still launching", "its worker not relaunched yet"])("shows a recovered pane while other sessions wait: %s", async (scenario) => {
    vi.useFakeTimers();
    const rootB = { ...root, id: "proj2", agents: root.agents?.map((a) => ({ ...a, id: "sup2", window: null })) };
    // The open session is released once its chat runs; its worker comes back after it (no window yet).
    const workerAs = { "its worker still launching": "starting", "its worker not relaunched yet": "paused" }[scenario as string];
    const coming = workerAs ? [{ ...worker, agents: worker.agents?.map((a) => ({ ...a, status: workerAs, window: null })) }] : [];
    const daemon = new FakeDaemon({ repos: [{ repo_root: REPO, name: "proj" }], sessions: [session, { ...session, id: "sup2" }], workspaces: [root, rootB, ...coming] });
    const client = daemon.client();
    const store = createAppStore();
    const meta = client.meta.bind(client);
    vi.spyOn(client, "meta").mockImplementation(async () => {
      const got = await meta();
      if (scenario === "events keeping the store stale") daemon.publish("agent.status", { repo_root: REPO, agent_id: "sup2", payload: { status: "starting" } });
      return { ...got, resuming: true, recovery: { done: 1, total: 2, pending: ["sup2"] } };
    });
    let finish!: (rows: typeof daemon.data.workspaces) => void;
    if (scenario === "a snapshot still in flight") {
      const read = client.snapshot.bind(client);
      vi.spyOn(client, "snapshot").mockImplementationOnce(() => new Promise((ok) => { finish = ok; })).mockImplementationOnce(read).mockReturnValue(new Promise(() => {}));
    } else if (scenario === "events keeping the store stale") {
      const inbox = client.inbox.bind(client);
      vi.spyOn(client, "inbox").mockImplementationOnce(inbox).mockReturnValue(new Promise(() => {}));
    }
    const sync = startSync({ client, store, connect: daemon.connect });
    renderApp(<App store={store} client={client} refresh={sync.refresh} initialRoute={{ screen: "session", root: "sup1", repo: REPO }} />);
    await act(async () => { await vi.advanceTimersByTimeAsync(scenario === "a snapshot still in flight" ? 300 : 1500); });
    expect(screen.getByTestId("terminal").textContent).toBe("sup1");
    // Live: no card over it, so it takes the keyboard.
    expect(screen.getByTestId("provider-surface").dataset.card).toBe("live");
    if (scenario === "a snapshot still in flight") {
      await act(async () => { finish([{ ...root, agents: root.agents?.map((a) => ({ ...a, window: windowOf("old") })) }, rootB]); });
      await act(async () => { await vi.advanceTimersByTimeAsync(300); });
      expect(store.getState().workspaces.find((w) => w.id === "proj")?.agents?.[0].window).toBe(windowOf("sup1"));
      expect(screen.getByTestId("terminal").textContent).toBe("sup1");
    } else if (scenario === "events keeping the store stale") {
      expect(daemon.viewed).toEqual(["sup1"]);
    } else if (scenario === "its worker not relaunched yet") {
      // Still to come while the recovery goes on: on its way back, not paused (no Continue to race it).
      fireEvent.click(treeAgent("w1"));
      await act(async () => { await vi.advanceTimersByTimeAsync(100); });
      expect(paneWaits()).toBe(true);
    } else if (!workerAs) {
      expect(paneWaits()).toBe(false);
      expect(daemon.prioritized).toEqual([]);
      fireEvent.click(treeSession("sup2"));
      await act(async () => { await vi.advanceTimersByTimeAsync(500); });
      expect(paneWaits()).toBe(true);
      expect(daemon.prioritized).toEqual(["sup2"]);
    }
  });

  it.each(["paused feed", "delayed resuming feed"])("shows the open session once it is back from its chat's own row, while whole snapshots are still rendering: %s", async (scenario) => {
    vi.useFakeTimers();
    // The last daemon paused both on its way out; the feed may still have its old live row.
    const rootB = { ...root, id: "proj2", agents: root.agents?.map((a) => ({ ...a, id: "sup2", status: "paused", window: null })) };
    const pausedRoot = { ...root, agents: root.agents?.map((a) => ({ ...a, status: "paused", window: null })) };
    const daemon = new FakeDaemon({ repos: [{ repo_root: REPO, name: "proj" }], sessions: [{ ...session, status: scenario === "paused feed" ? "paused" : "idle" }, { ...session, id: "sup2", status: "paused" }], workspaces: [pausedRoot, rootB] });
    const client = daemon.client();
    const store = createAppStore();
    let pending = ["sup1", "sup2"];
    const meta = client.meta.bind(client);
    vi.spyOn(client, "meta").mockImplementation(async () => ({ ...await meta(), resuming: true, recovery: { done: 2 - pending.length, total: 2, pending } }));
    // Every read after the first is held: the daemon renders snapshots one at a time, seconds each meanwhile.
    const snapshot = client.snapshot.bind(client);
    vi.spyOn(client, "snapshot").mockImplementationOnce(snapshot).mockReturnValue(new Promise(() => {}));
    const sync = startSync({ client, store, connect: daemon.connect });
    renderApp(<App store={store} client={client} refresh={sync.refresh} initialRoute={{ screen: "session", root: "sup1", repo: REPO }} />);
    await act(async () => { await vi.advanceTimersByTimeAsync(1500); });
    expect(paneWaits()).toBe(true);
    let finishFeed: (() => void) | undefined;
    let finishFresh!: (rows: SessionDTO[]) => void;
    if (scenario === "delayed resuming feed") {
      // A feed read begun before sup1 returns arrives after the open pane is released.
      daemon.data.sessions = daemon.data.sessions.map((s) => ({ ...s, status: "resuming" }));
      const sessions = client.sessions.bind(client);
      vi.spyOn(client, "sessions").mockImplementationOnce(async (repo) => {
        const rows = await sessions(repo);
        return new Promise((ok) => { finishFeed = () => ok(rows); });
      }).mockImplementationOnce(() => new Promise((ok) => { finishFresh = ok; })).mockImplementation(sessions);
      daemon.publish("agent.status", { repo_root: REPO, agent_id: "sup2", payload: { status: "starting" } });
      await act(async () => { await vi.advanceTimersByTimeAsync(0); });
      expect(finishFeed).toBeDefined();
    }
    // sup1's chat is up in its new window; sup2 is still coming back.
    daemon.data.workspaces = [root, rootB];
    daemon.data.sessions = [session, { ...session, id: "sup2", status: "paused" }];
    pending = ["sup2"];
    daemon.publish("session.changed", { repo_root: REPO, root_id: "sup1", agent_id: "sup1", payload: {} });
    await act(async () => { await vi.advanceTimersByTimeAsync(600); });
    expect(screen.getByTestId("terminal").textContent).toBe("sup1");
    expect(screen.getByTestId("provider-surface").dataset.card).toBe("live");
    expect(daemon.sessionViews).toEqual(["sup1"]);
    if (!finishFeed) return;
    const pane = screen.getByTestId("terminal");
    // A later recovery update for the other session must leave the open pane live.
    daemon.data.workspaces = [root, { ...rootB, agents: rootB.agents?.map((a) => ({ ...a, status: "idle", window: windowOf("sup2") })) }];
    daemon.data.sessions = [session, { ...session, id: "sup2" }];
    pending = [];
    daemon.publish("session.changed", { repo_root: REPO, root_id: "sup2", agent_id: "sup2", payload: {} });
    await act(async () => { await vi.advanceTimersByTimeAsync(600); });
    await act(async () => { finishFeed!(); });
    expect(screen.getByTestId("provider-surface").dataset.card).toBe("live");
    expect(screen.getByTestId("terminal")).toBe(pane);
    expect(daemon.sessionViews).toEqual(["sup1"]);
    // A feed read begun after release finishes the barrier; a later real restart still shows.
    await act(async () => { finishFresh(daemon.data.sessions); });
    daemon.data.sessions = [{ ...session, status: "resuming" }, { ...session, id: "sup2" }];
    daemon.publish("agent.status", { repo_root: REPO, agent_id: "sup1", payload: { status: "starting" } });
    await act(async () => { await vi.advanceTimersByTimeAsync(0); });
    expect(screen.getByTestId("provider-surface").dataset.card).toBe("returning");
  });

  it("panes per session: a session that finishes coming back while its rows are being read is not shown from the old rows", async () => {
    vi.useFakeTimers();
    const at = (id: string, proj: string, window: string | null) => ({ ...root, id: proj, agents: root.agents?.map((a) => ({ ...a, id, window })) });
    const daemon = new FakeDaemon({
      repos: [{ repo_root: REPO, name: "proj" }],
      sessions: [session, { ...session, id: "sup2" }, { ...session, id: "sup3" }],
      workspaces: [root, at("sup2", "proj2", windowOf("old")), at("sup3", "proj3", null)],
    });
    const { client, store, sync } = connectDaemon(daemon);
    let pending = ["sup2", "sup3"];
    const meta = client.meta.bind(client);
    vi.spyOn(client, "meta").mockImplementation(async () => ({ ...await meta(), resuming: true, recovery: { done: 1, total: 3, pending } }));
    const snapshot = client.snapshot.bind(client);
    // sup2 finishes coming back after its rows were read, before the engine is asked again.
    let reads = 0;
    // The sync's own first read comes first; the gate's read is the second.
    vi.spyOn(client, "snapshot").mockImplementation(async () => { const rows = await snapshot(); if (++reads === 2) pending = ["sup3"]; return rows; });
    renderApp(<App store={store} client={client} refresh={sync.refresh} initialRoute={{ screen: "session", root: "sup1", repo: REPO }} />);
    await act(async () => { await vi.advanceTimersByTimeAsync(300); });
    expect(screen.getByTestId("terminal").textContent).toBe("sup1");
    fireEvent.click(treeSession("sup2"));
    await act(async () => { await vi.advanceTimersByTimeAsync(100); });
    expect(paneWaits()).toBe(true);
  });

  it("panes per session: a released session reopens a pane that closed while the engine was away, though its agent row is unchanged", async () => {
    vi.useFakeTimers();
    const at = (id: string, proj: string, window: string | null) => ({ ...root, id: proj, agents: root.agents?.map((a) => ({ ...a, id, window })) });
    const daemon = new FakeDaemon({
      repos: [{ repo_root: REPO, name: "proj" }],
      sessions: [session, { ...session, id: "sup2" }, { ...session, id: "sup3" }],
      workspaces: [root, at("sup2", "proj2", windowOf("sup2")), at("sup3", "proj3", null)],
    });
    const { client, store, sync } = connectDaemon(daemon);
    let live = { pid: 0, pending: ["sup3"] };
    const meta = client.meta.bind(client);
    vi.spyOn(client, "meta").mockImplementation(async () => {
      const got = await meta();
      return { ...got, pid: got.pid + live.pid, resuming: true, recovery: { done: 1, total: 3, pending: live.pending } };
    });
    renderApp(<App store={store} client={client} refresh={sync.refresh} initialRoute={{ screen: "session", root: "sup2", repo: REPO }} />);
    await act(async () => { await vi.advanceTimersByTimeAsync(1500); });
    expect(screen.getByTestId("terminal").textContent).toBe("sup2");
    fireEvent.click(screen.getByTestId("terminal-close"));
    expect(screen.queryByTestId("terminal")).toBeNull();
    // A new engine brings sup2 back: the same row, so only the session's release says its pane is new.
    live = { pid: 1, pending: ["sup2", "sup3"] };
    await act(async () => { await vi.advanceTimersByTimeAsync(1000); });
    expect(paneWaits()).toBe(true);
    live = { pid: 1, pending: ["sup3"] };
    await act(async () => { await vi.advanceTimersByTimeAsync(1500); });
    expect(screen.getByTestId("terminal").textContent).toBe("sup2");
    // Another session coming back leaves this one's pane be.
    const pane = screen.getByTestId("terminal");
    daemon.data.workspaces = [root, at("sup2", "proj2", windowOf("sup2")), at("sup3", "proj3", windowOf("sup3"))];
    live = { pid: 1, pending: [] };
    await act(async () => { await vi.advanceTimersByTimeAsync(1500); });
    expect(store.getState().workspaces.find((w) => w.id === "proj3")?.agents?.[0].window).toBe(windowOf("sup3"));
    expect(screen.getByTestId("terminal")).toBe(pane);
  });

  it("after an update: a session coming back is restarting, not paused; once back, the person's pause is a pause, there and after going elsewhere and back", async () => {
    vi.useFakeTimers();
    const at = (id: string, proj: string, window: string | null) => ({ ...root, id: proj, agents: root.agents?.map((a) => ({ ...a, id, window })) });
    // The last daemon paused sup2 on its way out: its row says paused and its root is in no snapshot.
    const daemon = new FakeDaemon({
      repos: [{ repo_root: REPO, name: "proj" }],
      sessions: [session, { ...session, id: "sup2", status: "paused" }, { ...session, id: "sup3", status: "paused" }],
      workspaces: [root, { ...root, id: "proj2", agents: [] }, { ...root, id: "proj3", agents: [] }],
    });
    const { client, store, sync } = connectDaemon(daemon);
    let pending = ["sup2", "sup3"];
    const meta = client.meta.bind(client);
    vi.spyOn(client, "meta").mockImplementation(async () => ({ ...await meta(), resuming: true, recovery: { done: 3 - pending.length, total: 3, pending } }));
    const bar = () => within(screen.getByTestId("session-bar"));
    const state = () => bar().getByTestId("session-status").dataset.state;
    renderApp(<App store={store} client={client} refresh={sync.refresh} initialRoute={{ screen: "session", root: "sup2", repo: REPO }} />);
    await act(async () => { await vi.advanceTimersByTimeAsync(1500); });
    expect(state()).toBe("restarting");
    expect(bar().queryByRole("button", { name: "Continue" })).toBeNull();
    // sup2 is back, sup3 still coming; the sessions feed's reads fail for now, so its row still says paused.
    const sessions = client.sessions.bind(client);
    let failing = true;
    vi.spyOn(client, "sessions").mockImplementation(async (repo) => {
      if (failing) throw new Error("engine busy");
      return sessions(repo);
    });
    daemon.data.sessions = [session, { ...session, id: "sup2" }, { ...session, id: "sup3", status: "paused" }];
    daemon.data.workspaces = [root, at("sup2", "proj2", windowOf("sup2")), { ...root, id: "proj3", agents: [] }];
    pending = ["sup3"];
    await act(async () => { await vi.advanceTimersByTimeAsync(1500); });
    expect(state()).toBe("restarting");
    expect(bar().queryByRole("button", { name: "Continue" })).toBeNull();
    // A read that answers: live.
    failing = false;
    await act(async () => { await vi.advanceTimersByTimeAsync(1500); });
    expect(screen.getByTestId("terminal").textContent).toBe("sup2");
    // The person pauses it while sup3 is still coming back: paused, with Continue.
    fireEvent.click(bar().getByRole("button", { name: "Pause" }));
    await act(async () => { await vi.advanceTimersByTimeAsync(1500); });
    expect(state()).not.toBe("restarting");
    expect(bar().getByRole("button", { name: "Continue" })).toBeTruthy();
    // Elsewhere and back (the session's view is a new one): still paused, still Continue.
    fireEvent.click(treeSession("sup1"));
    await act(async () => { await vi.advanceTimersByTimeAsync(100); });
    if (!treeSession("sup2")) fireEvent.click(within(nav()).getByRole("button", { name: /Paused · / }));
    fireEvent.click(treeSession("sup2"));
    await act(async () => { await vi.advanceTimersByTimeAsync(100); });
    expect(bar().getByTestId(/^(agent|session)-id$/).textContent).toBe("sup2");
    expect(state()).not.toBe("restarting");
    expect(bar().getByRole("button", { name: "Continue" })).toBeTruthy();
  });

  it.each([false, true])("after an update: recovery ending while the feed's row still says paused (read before the return) never shows the paused screen; the fresh row shows it live (recovery outlasts the startup deadline: %s)", async (late) => {
    vi.useFakeTimers();
    // The last daemon paused sup2 on its way out: its row says paused and its root is in no snapshot.
    const daemon = new FakeDaemon({
      repos: [{ repo_root: REPO, name: "proj" }],
      sessions: [session, { ...session, id: "sup2", status: "paused" }],
      workspaces: [root, { ...root, id: "proj2", agents: [] }],
    });
    const { client, store, sync } = connectDaemon(daemon);
    let resuming = true;
    const meta = client.meta.bind(client);
    vi.spyOn(client, "meta").mockImplementation(async () => ({ ...await meta(), resuming, recovered_at: resuming ? null : Date.now() / 1000,
      recovery: resuming ? { done: 0, total: 1, pending: ["sup2"] } : null, recovery_sessions: ["sup2"] }));
    // The paused screen in any form: the surface's paused card, the bar's paused state or its Continue, Reopen.
    const bar = () => within(screen.getByTestId("session-bar"));
    const pausedShown = () => screen.queryByTestId("state-card")?.dataset.kind === "ended"
      || bar().getByTestId("session-status").dataset.state === "paused"
      || !!bar().queryByRole("button", { name: "Continue" })
      || !!screen.queryByRole("button", { name: "Reopen" });
    renderApp(<App store={store} client={client} refresh={sync.refresh} initialRoute={{ screen: "session", root: "sup2", repo: REPO }} />);
    await act(async () => { await vi.advanceTimersByTimeAsync(1500); });
    expect(bar().getByTestId("session-status").dataset.state).toBe("restarting");
    // Still coming back past the gate's startup deadline, the feed's reads answering (paused, as the engine lists it meanwhile).
    for (let t = 0; late && t < 32; t++) {
      await act(async () => { await vi.advanceTimersByTimeAsync(1000); });
      expect(pausedShown()).toBe(false);
    }
    // The feed's reads stall from here: the row the app holds is the one read before sup2 came back (paused).
    const sessions = client.sessions.bind(client);
    let failing = true;
    vi.spyOn(client, "sessions").mockImplementation(async (repo) => {
      if (failing) throw new Error("engine busy");
      return sessions(repo);
    });
    // sup2 is back and recovery is over: pending cleared, the snapshot has its chat.
    daemon.data.sessions = [session, { ...session, id: "sup2" }];
    daemon.data.workspaces = [root, { ...root, id: "proj2", agents: root.agents?.map((a) => ({ ...a, id: "sup2", window: windowOf("sup2") })) }];
    resuming = false;
    for (let t = 0; t < 30; t++) {
      await act(async () => { await vi.advanceTimersByTimeAsync(100); });
      expect(pausedShown()).toBe(false);
    }
    // The fresh row answers: live, and never paused on the way.
    failing = false;
    for (let t = 0; t < 20; t++) {
      await act(async () => { await vi.advanceTimersByTimeAsync(100); });
      expect(pausedShown()).toBe(false);
    }
    expect(screen.getByTestId("terminal").textContent).toBe("sup2");
  });

  it.each([false, true])("after an update: a session back before any read the app has shows its pane stays restarting, not stopped or paused, through the end of recovery (back before the app first asks: %s)", async (early) => {
    vi.useFakeTimers();
    const at = (id: string, proj: string, window: string | null) => ({ ...root, id: proj, agents: root.agents?.map((a) => ({ ...a, id, window })) });
    // The engine is bringing sup2 and sup3 back: their feed rows say so, and the last daemon's pause left their roots in no snapshot.
    const daemon = new FakeDaemon({
      repos: [{ repo_root: REPO, name: "proj" }],
      sessions: [session, { ...session, id: "sup2", status: "resuming" }, { ...session, id: "sup3", status: "resuming" }],
      workspaces: [root, { ...root, id: "proj2", agents: [] }, { ...root, id: "proj3", agents: [] }],
    });
    const { client, store, sync } = connectDaemon(daemon);
    let live = { resuming: true, pending: ["sup2", "sup3"] };
    const meta = client.meta.bind(client);
    vi.spyOn(client, "meta").mockImplementation(async () => ({ ...await meta(), resuming: live.resuming, recovered_at: live.resuming ? null : Date.now() / 1000,
      recovery: live.resuming ? { done: 3 - live.pending.length, total: 3, pending: live.pending } : null, recovery_sessions: ["sup2", "sup3"] }));
    // sup2's chat runs: the engine lists it live, no longer pending.
    const released = () => {
      daemon.data.sessions = [session, { ...session, id: "sup2" }, { ...session, id: "sup3", status: "resuming" }];
      daemon.data.workspaces = [root, at("sup2", "proj2", windowOf("sup2")), { ...root, id: "proj3", agents: [] }];
      live = { resuming: true, pending: ["sup3"] };
    };
    // The app's rows were read before that, and its first look at the engine comes after it.
    if (early) {
      await act(() => sync.refresh());
      released();
    }
    // Snapshots are slow while sessions launch: a read begun before sup2's release lands after it, and after recovery's end.
    const read = client.snapshot.bind(client);
    vi.spyOn(client, "snapshot").mockImplementation(async () => {
      const rows = await read();
      return new Promise((ok) => setTimeout(() => ok(rows), 4000));
    });
    // Its pane (live), or that it is coming back, and whether its surface says it stopped (paused, ended).
    const shown = () => [screen.queryByTestId("terminal")?.textContent === "sup2" ? "live"
      : ["restarting", "resuming"].includes(within(screen.getByTestId("session-bar")).getByTestId("session-status").dataset.state ?? "") ? "restarting" : "other",
    ["ended", "failed"].includes(screen.queryByTestId("state-card")?.dataset.kind ?? "")];
    renderApp(<App store={store} client={client} refresh={sync.refresh} initialRoute={{ screen: "session", root: "sup2", repo: REPO }} />);
    await act(async () => { await vi.advanceTimersByTimeAsync(1500); });
    // Back already: its chat's own row shows its pane, those slow reads still out.
    expect(shown()).toEqual([early ? "live" : "restarting", false]);
    // Before any snapshot the app has holds its root.
    if (!early) released();
    act(() => daemon.publish("session.changed", { root_id: "sup2" }));
    await act(async () => { await vi.advanceTimersByTimeAsync(600); });
    expect(shown()).toEqual(["live", false]);
    // sup3 too, and recovery is over, those reads still out: the feed's own rows read since say paused for neither.
    daemon.data.sessions = [session, { ...session, id: "sup2" }, { ...session, id: "sup3" }];
    daemon.data.workspaces = [root, at("sup2", "proj2", windowOf("sup2")), at("sup3", "proj3", windowOf("sup3"))];
    live = { resuming: false, pending: [] };
    act(() => daemon.publish("session.changed", { root_id: "sup3" }));
    await act(async () => { await vi.advanceTimersByTimeAsync(600); });
    expect(shown()).toEqual(["live", false]);
    // The reads land: still its pane.
    await act(async () => { await vi.advanceTimersByTimeAsync(9000); });
    expect(shown()).toEqual(["live", false]);
  });

  it.each([false, true])("after an update: the event of a session's return has the app look at once, so the next read shows its pane (recovery over by then: %s)", async (ended) => {
    vi.useFakeTimers();
    const at = (id: string, proj: string, window: string | null) => ({ ...root, id: proj, agents: root.agents?.map((a) => ({ ...a, id, window })) });
    const daemon = new FakeDaemon({
      repos: [{ repo_root: REPO, name: "proj" }],
      sessions: [session, { ...session, id: "sup2", status: "resuming" }, { ...session, id: "sup3", status: "resuming" }],
      workspaces: [root, { ...root, id: "proj2", agents: [] }, { ...root, id: "proj3", agents: [] }],
    });
    const { client, store, sync } = connectDaemon(daemon);
    let pending = ["sup2", "sup3"];
    let resuming = true;
    // The engine's answers take a while too (its meta comes after the read the event starts has begun).
    let answer = 0;
    const meta = client.meta.bind(client);
    vi.spyOn(client, "meta").mockImplementation(async () => {
      const got = { ...await meta(), resuming, recovered_at: resuming ? null : Date.now() / 1000,
        recovery: resuming ? { done: 3 - pending.length, total: 3, pending } : null, recovery_sessions: ["sup2", "sup3"] };
      return answer ? new Promise((ok) => setTimeout(() => ok(got), answer)) : got;
    });
    let slow = false;
    const read = client.snapshot.bind(client);
    vi.spyOn(client, "snapshot").mockImplementation(async () => {
      const rows = await read();
      return slow ? new Promise((ok) => setTimeout(() => ok(rows), 4000)) : rows;
    });
    renderApp(<App store={store} client={client} refresh={sync.refresh} initialRoute={{ screen: "session", root: "sup2", repo: REPO }} />);
    await act(async () => { await vi.advanceTimersByTimeAsync(1500); });
    slow = true;      // the gate's next reads are out a while, as sessions launch
    await act(async () => { await vi.advanceTimersByTimeAsync(1000); });
    // sup2's chat runs (ended: sup3's too, recovery over), and its return's event arrives: well before the
    // gate's next look. The read the event starts is quick, but begins before the engine's answer says so.
    daemon.data.sessions = [session, { ...session, id: "sup2" }, { ...session, id: "sup3", status: ended ? "idle" : "resuming" }];
    daemon.data.workspaces = [root, at("sup2", "proj2", windowOf("sup2")), ended ? at("sup3", "proj3", windowOf("sup3")) : { ...root, id: "proj3", agents: [] }];
    pending = ["sup3"];
    resuming = !ended;
    slow = false;
    answer = 100;
    act(() => daemon.publish("session.changed", { root_id: "sup2" }));
    await act(async () => { await vi.advanceTimersByTimeAsync(150); });
    expect(screen.getByTestId("terminal").textContent).toBe("sup2");
  });

  it.each(["a feed read begun before its return answers after it", "the startup deadline passes mid-recovery", "the stream reconnects mid-recovery"])("update restart: every row paused, the sessions coming back one by one, the view is never paused until the engine says so after recovery (%s)", async (order) => {
    vi.useFakeTimers();
    const at = (id: string, window: string | null) => ({ ...root, id: `proj-${id}`, agents: root.agents?.map((a) => ({ ...a, id, window })) });
    const none = (id: string) => ({ ...root, id: `proj-${id}`, agents: [] });
    const row = (id: string, status: string) => ({ ...session, id, workspace_id: `proj-${id}`, status });
    // The last daemon paused every session on its way out: every row says paused, no root in any snapshot.
    const daemon = new FakeDaemon({
      repos: [{ repo_root: REPO, name: "proj" }],
      sessions: ["sup2", "sup3", "sup4"].map((id) => row(id, "paused")),
      workspaces: ["sup2", "sup3", "sup4"].map(none),
    });
    const { client, store, sync } = connectDaemon(daemon);
    let engine = { resuming: true, pending: ["sup2", "sup3", "sup4"] };
    const meta = client.meta.bind(client);
    vi.spyOn(client, "meta").mockImplementation(async () => ({ ...await meta(), resuming: engine.resuming, recovered_at: engine.resuming ? null : Date.now() / 1000,
      recovery: engine.resuming ? { done: 3 - engine.pending.length, total: 3, pending: engine.pending } : null, recovery_sessions: ["sup2", "sup3", "sup4"] }));
    // The feed's reads: rows as they are when asked; held, they answer only when let go.
    const sessions = client.sessions.bind(client);
    let held: (() => void)[] | null = null;
    vi.spyOn(client, "sessions").mockImplementation(async (repo) => {
      const rows = await sessions(repo);
      const hold = held;
      return hold ? new Promise((ok) => hold.push(() => ok(rows))) : rows;
    });
    // A session's status changes as the engine says it (its event marks the store's rows stale).
    const say = (id: string, status: string) => act(() => void daemon.publish("agent.status", { root_id: id, agent_id: id, payload: { status } }));
    const back = (id: string) => {
      daemon.data.sessions = daemon.data.sessions.map((s) => (s.id === id ? { ...s, status: "idle" } : s));
      daemon.data.workspaces = daemon.data.workspaces.map((w) => (w.id === `proj-${id}` ? at(id, windowOf(id)) : w));
      engine = { resuming: true, pending: engine.pending.filter((p) => p !== id) };
      say(id, "idle");
    };
    // The engine's liveness sweep, every 2 s: whether each session's pane is up (none is until it is back).
    const look = () => ({ type: "liveness" as const, agents: Object.fromEntries(["sup2", "sup3", "sup4"].map((id) => [id, !engine.pending.includes(id) && daemon.data.sessions.some((s) => s.id === id && s.status !== "paused")])), gone: [] });
    const sweep = () => act(() => daemon.send(look()));
    // The paused screen, by state: the bar's paused state or the surface's ended card.
    const pausedShown = () => screen.queryByTestId("session-status")?.dataset.state === "paused" || screen.queryByTestId("state-card")?.dataset.kind === "ended";
    let clock = 0;
    const watch = async (ms: number) => {
      for (let t = 0; t < ms; t += 100) {
        if ((clock += 100) % 2000 === 0) sweep();
        await act(async () => { await vi.advanceTimersByTimeAsync(100); });
        expect(pausedShown()).toBe(false);
      }
    };
    renderApp(<App store={store} client={client} refresh={sync.refresh} initialRoute={{ screen: "session", root: "sup3", repo: REPO }} />);
    await watch(1500);
    expect(screen.getByTestId("session-status").dataset.state).toBe("restarting");
    // Another session first.
    back("sup2");
    await watch(1000);
    if (order === "the startup deadline passes mid-recovery") await watch(30000);
    if (order === "the stream reconnects mid-recovery") {
      act(() => daemon.drop());
      await watch(3000);
      expect(store.getState().connection).toBe("open");
    }
    if (order === "a feed read begun before its return answers after it") {
      held = [];
      say("sup2", "processing");
      await watch(100);
    }
    // A sweep looks at the panes (sup3's is down), and sends what it saw only after sup3 is back and shown.
    const late = look();
    // The one on screen.
    back("sup3");
    await watch(1500);
    if (held) {
      const go = held;
      held = null;
      go.forEach((answer) => answer());
      await watch(1500);
    }
    expect(screen.getByTestId("terminal").textContent).toBe("sup3");
    act(() => daemon.send(late));
    await watch(1000);
    expect(screen.getByTestId("terminal").textContent).toBe("sup3");
    // sup4 doesn't come back: recovery is over, its row paused.
    engine = { resuming: false, pending: [] };
    say("sup4", "paused");
    await watch(2000);
    expect(screen.getByTestId("terminal").textContent).toBe("sup3");
    // After recovery the engine says sup3 is paused (stopped elsewhere): that shows.
    daemon.data.sessions = daemon.data.sessions.map((s) => (s.id === "sup3" ? { ...s, status: "paused" } : s));
    daemon.data.workspaces = daemon.data.workspaces.map((w) => (w.id === "proj-sup3" ? none("sup3") : w));
    say("sup3", "paused");
    await act(async () => { await vi.advanceTimersByTimeAsync(2000); });
    console.log("END", screen.queryByTestId("session-status")?.dataset.state, screen.queryByTestId("state-card")?.dataset.kind, screen.queryByTestId("terminal")?.textContent);
    expect(pausedShown()).toBe(true);
  });

  it("test_update_relaunch: a session's pane shown during recovery is not reopened when the recovery ends", async () => {
    vi.useFakeTimers();
    const sup2 = { ...root, id: "proj2", agents: root.agents?.map((a) => ({ ...a, id: "sup2", window: windowOf("sup2") })) };
    const daemon = new FakeDaemon({
      repos: [{ repo_root: REPO, name: "proj" }],
      sessions: [session, { ...session, id: "sup2" }],
      workspaces: [root, sup2],
    });
    const client = daemon.client();
    const store = createAppStore();
    const sync = startSync({ client, store, connect: daemon.connect });
    let resuming = true;
    const meta = client.meta.bind(client);
    vi.spyOn(client, "meta").mockImplementation(async () => ({ ...await meta(), resuming, ...(resuming ? { recovery: { done: 1, total: 2, pending: ["sup1"] } } : {}) }));
    try {
      renderApp(<App store={store} client={client} refresh={sync.refresh} initialRoute={{ screen: "session", root: "sup2", repo: REPO }} />);
      await act(async () => { await vi.advanceTimersByTimeAsync(1500); });
      const pane = screen.getByTestId("terminal");
      expect(pane.textContent).toBe("sup2");
      resuming = false;
      await act(async () => { await vi.advanceTimersByTimeAsync(1500); });
      expect(screen.getByTestId("terminal")).toBe(pane);
    } finally { sync.stop(); vi.useRealTimers(); }
  });

  it("test_update_relaunch: ready when chats return while worker panes still resume", async () => {
    vi.useFakeTimers();
    vi.mocked(startupStep).mockClear();
    const steps = () => vi.mocked(startupStep).mock.calls.map(([step]) => step);
    const oldSup1Target = windowOf("sup1-old");
    const oldW1Target = windowOf("w1-old");
    const oldSup2Target = windowOf("sup2-old");
    const oldW2Target = windowOf("w2-old");
    const oldW2bTarget = windowOf("w2b-old");
    const newSup1Target = windowOf("sup1-new");
    const newSup2Target = windowOf("sup2-new");
    const newW2Target = windowOf("w2-new");
    const newW2bTarget = windowOf("w2b-new");
    const sup1Row = (status: string, target: string | null) => ({
      ...root, id: "proj", agents: root.agents?.map((a) => ({ ...a, id: "sup1", status, window: target })),
    });
    const w1Row = (status: string, target: string | null) => ({
      ...worker, id: "proj/feat-ls", agents: worker.agents?.map((a) => ({ ...a, id: "w1", parent_id: "sup1", status, window: target })),
    });
    const sup2Row = (status: string, target: string | null) => ({
      ...root, id: "proj/sup2", agents: root.agents?.map((a) => ({ ...a, id: "sup2", status, window: target })),
    });
    const w2Row = (status: string, target: string | null) => ({
      ...worker, id: "proj/sup2-w2", agents: worker.agents?.map((a) => ({ ...a, id: "w2", parent_id: "sup2", status, window: target })),
    });
    const w2bRow = (status: string, target: string | null) => ({
      ...worker, id: "proj/sup2-w2b", agents: worker.agents?.map((a) => ({ ...a, id: "w2b", parent_id: "sup2", status, window: target })),
    });
    const daemon = new FakeDaemon({
      repos: [{ repo_root: REPO, name: "proj" }],
      sessions: [
        { ...session, id: "sup1", workspace_id: "proj", status: "paused" },
        { ...session, id: "sup2", workspace_id: "proj/sup2", status: "paused" },
      ],
      workspaces: [
        sup1Row("paused", oldSup1Target), w1Row("paused", oldW1Target),
        sup2Row("paused", oldSup2Target), w2Row("paused", oldW2Target), w2bRow("paused", oldW2bTarget),
      ],
    });
    const { client, store, sync } = connectDaemon(daemon);
    let resuming = true;
    let roots: Record<string, "pending" | "released" | "failed" | "skipped"> = { sup1: "pending", sup2: "pending" };
    let finished: string[] = [];
    const meta = client.meta.bind(client);
    let metaCalls = 0;
    let rejectMeta = false;
    let holdMeta: (() => void)[] | null = null;
    vi.spyOn(client, "meta").mockImplementation(async () => {
      metaCalls++;
      if (rejectMeta) throw new Error("meta unavailable");
      const answer = {
        ...await meta(),
        resuming,
        recovered_at: resuming ? null : Date.now() / 1000,
        recovery: resuming ? {
          done: finished.length,
          total: 2,
          pending: Object.entries(roots).filter(([, state]) => state === "pending").map(([id]) => id),
          roots: { ...roots },
          finished: [...finished],
        } : null,
        recovery_sessions: ["sup1", "sup2"],
      };
      const held = holdMeta;
      return held ? new Promise((ok) => held.push(() => ok(answer))) : answer;
    });
    const readSnapshot = client.snapshot.bind(client);
    let holdSnapshot: (() => void)[] | null = null;
    vi.spyOn(client, "snapshot").mockImplementation(async () => {
      const rows = await readSnapshot();
      const held = holdSnapshot;
      return held ? new Promise((ok) => held.push(() => ok(rows))) : rows;
    });

    const attachedTargets: string[] = [];
    let lastTerminal: Element | null = null;
    let lastTarget: string | null = null;
    const recordTerminal = () => {
      const el = screen.queryByTestId("terminal");
      const target = el?.getAttribute("data-target") ?? null;
      if (el && (el !== lastTerminal || target !== lastTarget) && target) attachedTargets.push(target);
      lastTerminal = el;
      lastTarget = target;
    };
    const observer = new MutationObserver(recordTerminal);
    observer.observe(document.body, { childList: true, subtree: true, attributes: true, attributeFilter: ["data-target"] });

    try {
      renderApp(<App store={store} client={client} refresh={sync.refresh} initialRoute={{ screen: "session", root: "sup1", repo: REPO }} />);
      await act(async () => { await vi.advanceTimersByTimeAsync(1000); });
      expect(paneWaits()).toBe(true);
      expect(steps()).not.toContain("panes_ready");

      // +3.78 s: viewed chat sup1 releases while sup2 and all workers are still recovering.
      await act(async () => { await vi.advanceTimersByTimeAsync(2780); });
      daemon.data.sessions = [
        { ...session, id: "sup1", workspace_id: "proj", status: "idle" },
        { ...session, id: "sup2", workspace_id: "proj/sup2", status: "paused" },
      ];
      daemon.data.workspaces = [
        sup1Row("idle", newSup1Target), w1Row("paused", oldW1Target),
        sup2Row("paused", oldSup2Target), w2Row("paused", oldW2Target), w2bRow("paused", oldW2bTarget),
      ];
      roots = { sup1: "released", sup2: "pending" };
      act(() => daemon.publish("session.changed", { root_id: "sup1" }));
      await act(async () => { await vi.advanceTimersByTimeAsync(1000); });
      const rootPane = screen.getByTestId("terminal");
      expect(rootPane.getAttribute("data-target")).toBe(newSup1Target);
      expect(steps()).not.toContain("panes_ready");

      // Hold a snapshot begun before the last root releases, carrying a stale window for sup2.
      daemon.data.workspaces = [
        sup1Row("idle", newSup1Target), w1Row("paused", oldW1Target),
        sup2Row("idle", oldSup2Target), w2Row("paused", oldW2Target), w2bRow("paused", oldW2bTarget),
      ];
      holdSnapshot = [];
      await act(async () => { await vi.advanceTimersByTimeAsync(1000); });
      expect(holdSnapshot.length).toBeGreaterThan(0);

      // +13.73 s: last root sup2 releases with its new window while workers stay paused and meta.resuming stays true.
      await act(async () => { await vi.advanceTimersByTimeAsync(7950); });
      const staleReads = holdSnapshot;
      daemon.data.sessions = [
        { ...session, id: "sup1", workspace_id: "proj", status: "idle" },
        { ...session, id: "sup2", workspace_id: "proj/sup2", status: "idle" },
      ];
      daemon.data.workspaces = [
        sup1Row("idle", newSup1Target), w1Row("paused", oldW1Target),
        sup2Row("idle", newSup2Target), w2Row("paused", oldW2Target), w2bRow("paused", oldW2bTarget),
      ];
      roots = { sup1: "released", sup2: "released" };
      // Deliver the stale snapshot first (begun before sup2's release): global readiness must not fire from it.
      const holdFresh: (() => void)[] = [];
      holdSnapshot = holdFresh;
      act(() => daemon.publish("session.changed", { root_id: "sup2" }));
      await act(async () => { await vi.advanceTimersByTimeAsync(100); });
      await act(async () => { staleReads.forEach((deliver) => deliver()); await vi.advanceTimersByTimeAsync(100); });
      expect(steps()).not.toContain("panes_ready");

      // Deliver the fresh snapshot begun after sup2's release: panes_ready fires while workers still show returning.
      holdSnapshot = null;
      await act(async () => { holdFresh.forEach((deliver) => deliver()); await vi.advanceTimersByTimeAsync(600); });
      expect(steps()).toContain("panes_ready");
      expect(steps()).not.toContain("recovery_complete");
      expect(screen.getByTestId("terminal")).toBe(rootPane);

      // +14.50 s: w2 gets a fresh usable window while its session turn (sup2) is still open (sibling w2b still reconciling).
      // First verify that a rejected meta request on an eligible snapshot does not spin in an unbounded request loop.
      fireEvent.click(treeAgent("w2"));
      await act(async () => { await vi.advanceTimersByTimeAsync(100); });
      expect(screen.getByTestId("state-card").dataset.kind).toBe("returning");
      expect(attachedTargets).not.toContain(oldW2Target);
      daemon.data.workspaces = [
        sup1Row("idle", newSup1Target), w1Row("paused", oldW1Target),
        sup2Row("idle", newSup2Target), w2Row("idle", newW2Target), w2bRow("paused", oldW2bTarget),
      ];
      rejectMeta = true;
      const callsBeforeReject = metaCalls;
      act(() => daemon.publish("agent.status", { root_id: "sup2", agent_id: "w2", payload: { status: "idle" } }));
      await act(async () => { await vi.advanceTimersByTimeAsync(100); });
      expect(metaCalls - callsBeforeReject).toBeGreaterThanOrEqual(1);
      expect(metaCalls - callsBeforeReject).toBeLessThanOrEqual(2);
      expect(screen.getByTestId("state-card").dataset.kind).toBe("returning");
      rejectMeta = false;

      // Interleave a held meta response for snapshot A (where w2b was previously usable at oldW2bTarget),
      // a newer contradictory snapshot B (where w2b is paused at oldW2bTarget), and a status-only idle event
      // for w2b preserving oldW2bTarget: A's delayed meta must not certify w2b, while B certifies w2 on newW2Target.
      const heldMetaReads: (() => void)[] = [];
      holdMeta = heldMetaReads;
      daemon.data.workspaces = [
        sup1Row("idle", newSup1Target), w1Row("paused", oldW1Target),
        sup2Row("idle", newSup2Target), w2Row("idle", newW2Target), w2bRow("idle", oldW2bTarget),
      ];
      await act(async () => { await sync.refresh(); });
      expect(heldMetaReads.length).toBeGreaterThan(0);
      daemon.data.workspaces = [
        sup1Row("idle", newSup1Target), w1Row("paused", oldW1Target),
        sup2Row("idle", newSup2Target), w2Row("idle", newW2Target), w2bRow("paused", oldW2bTarget),
      ];
      await act(async () => { await sync.refresh(); });
      const holdPreW2b: (() => void)[] = [];
      holdSnapshot = holdPreW2b;
      act(() => daemon.publish("agent.status", { root_id: "sup2", agent_id: "w2b", payload: { status: "idle" } }));
      await act(async () => { await vi.advanceTimersByTimeAsync(50); });
      holdMeta = null;
      await act(async () => { heldMetaReads.forEach((deliver) => deliver()); await vi.advanceTimersByTimeAsync(100); });
      expect(screen.getByTestId("terminal").getAttribute("data-target")).toBe(newW2Target);
      expect(attachedTargets.filter((t) => t === newW2Target)).toHaveLength(1);

      // Sibling w2b's previously usable target was invalidated by newer snapshot B before the status-only event;
      // it must stay returning and oldW2bTarget must never attach.
      fireEvent.click(treeAgent("w2b"));
      await act(async () => { await vi.advanceTimersByTimeAsync(100); });
      expect(screen.getByTestId("state-card").dataset.kind).toBe("returning");
      expect(screen.queryByTestId("terminal")).toBeNull();
      expect(attachedTargets).not.toContain(oldW2bTarget);
      holdSnapshot = null;
      await act(async () => { holdPreW2b.forEach((deliver) => deliver()); await vi.advanceTimersByTimeAsync(200); });

      // +15.76 s: sup1's worker turn ends (w1 remains paused) while sup2's w2b keeps meta.resuming true.
      // Drop and reconnect the stream on the same PID between the completion signal and its snapshot:
      // the completion ticket must be reissued for the new connectionGeneration so w1 still settles to paused.
      fireEvent.click(treeAgent("w1"));
      await act(async () => { await vi.advanceTimersByTimeAsync(100); });
      expect(screen.getByTestId("state-card").dataset.kind).toBe("returning");
      const holdPreReconnect: (() => void)[] = [];
      holdSnapshot = holdPreReconnect;
      finished = ["sup1"];
      daemon.data.workspaces = [
        sup1Row("idle", newSup1Target), w1Row("paused", null),
        sup2Row("idle", newSup2Target), w2Row("idle", newW2Target), w2bRow("paused", oldW2bTarget),
      ];
      act(() => daemon.publish("session.changed", { root_id: "sup1" }));
      await act(async () => { await vi.advanceTimersByTimeAsync(100); });
      expect(holdPreReconnect.length).toBeGreaterThan(0);
      const holdPostReconnect: (() => void)[] = [];
      holdSnapshot = holdPostReconnect;
      act(() => daemon.drop());
      await act(async () => { await vi.advanceTimersByTimeAsync(3000); });
      expect(store.getState().connection).toBe("open");
      // Release pre-reconnect snapshots (old generation): w1 stays returning until a fresh post-reconnect snapshot lands.
      await act(async () => { holdPreReconnect.forEach((deliver) => deliver()); await vi.advanceTimersByTimeAsync(100); });
      expect(screen.getByTestId("state-card").dataset.kind).toBe("returning");
      // Release post-reconnect fresh snapshots: w1 settles to its actual paused state while sup2 keeps resuming true.
      holdSnapshot = null;
      await act(async () => { holdPostReconnect.forEach((deliver) => deliver()); await vi.advanceTimersByTimeAsync(700); });
      expect(screen.getByTestId("state-card").dataset.kind).toBe("ended");
      expect(steps()).not.toContain("recovery_complete");

      // Return to sup1's root chat before recovery completes to verify its mounted view survives completion and the held final snapshot.
      fireEvent.click(treeSession("sup1"));
      await act(async () => { await vi.advanceTimersByTimeAsync(100); });
      const rootBeforeComplete = screen.getByTestId("terminal");
      expect(rootBeforeComplete.getAttribute("data-target")).toBe(newSup1Target);

      // +22.29 s: release w2b with a fresh valid window and complete recovery while holding the final snapshot.
      // recovery_complete must fire from validated current-daemon meta while the final snapshot is still held,
      // and the attached root terminal must stay mounted across both the mark and the final snapshot landing.
      await act(async () => { await vi.advanceTimersByTimeAsync(2230); });
      const holdFinal: (() => void)[] = [];
      holdSnapshot = holdFinal;
      daemon.data.workspaces = [
        sup1Row("idle", newSup1Target), w1Row("paused", null),
        sup2Row("idle", newSup2Target), w2Row("idle", newW2Target), w2bRow("idle", newW2bTarget),
      ];
      resuming = false;
      finished = ["sup1", "sup2"];
      act(() => daemon.publish("agent.status", { root_id: "sup2", agent_id: "w2b", payload: { status: "idle" } }));
      await act(async () => { await vi.advanceTimersByTimeAsync(1000); });
      expect(holdFinal.length).toBeGreaterThan(0);
      expect(steps()).toContain("recovery_complete");
      expect(screen.getByTestId("terminal")).toBe(rootBeforeComplete);
      // Snapshot barrier still holds back final rows until the held final snapshot answers.
      expect(store.getState().workspaces.find((w) => w.id === "proj/sup2-w2b")?.agents?.[0].window).toBe(oldW2bTarget);

      // Release the final snapshot: root view stays mounted and w2b attaches once to its fresh valid window.
      holdSnapshot = null;
      await act(async () => { holdFinal.forEach((deliver) => deliver()); await vi.advanceTimersByTimeAsync(600); });
      expect(screen.getByTestId("terminal")).toBe(rootBeforeComplete);
      fireEvent.click(treeAgent("w2b"));
      await act(async () => { await vi.advanceTimersByTimeAsync(200); });
      expect(screen.getByTestId("terminal").getAttribute("data-target")).toBe(newW2bTarget);
      expect(attachedTargets.filter((t) => t === newW2bTarget)).toHaveLength(1);
      expect(attachedTargets).not.toContain(oldW1Target);
      expect(attachedTargets).not.toContain(oldW2Target);
      expect(attachedTargets).not.toContain(oldW2bTarget);
    } finally {
      observer.disconnect();
      sync.stop();
      vi.useRealTimers();
    }
  });

  it.each([false, true])("releases the pane from its first post-recovery read while recovery changes (other sessions: %s)", async (others) => {
    vi.useFakeTimers();
    const at = (id: string, proj: string, window: string | null) => ({ ...root, id: proj, agents: root.agents?.map((a) => ({ ...a, id, window })) });
    const daemon = new FakeDaemon({
      repos: [{ repo_root: REPO, name: "proj" }],
      sessions: others ? [session, { ...session, id: "sup2" }, { ...session, id: "sup3" }] : [session],
      workspaces: others ? [root, at("sup2", "proj2", null), at("sup3", "proj3", null)] : [{ ...root, agents: root.agents?.map((a) => ({ ...a, window: null })) }],
    });
    const client = daemon.client();
    const store = createAppStore();
    const SLOW = 4000;
    let pending = others ? ["sup2", "sup3"] : ["sup1"];
    let resuming = true, reads = 0;
    const meta = client.meta.bind(client);
    vi.spyOn(client, "meta").mockImplementation(async () => ({ ...await meta(), resuming, recovery: resuming ? { done: (others ? 3 : 1) - pending.length, total: others ? 3 : 1, pending } : undefined }));
    const read = client.snapshot.bind(client);
    vi.spyOn(client, "snapshot").mockImplementation(async () => {
      reads++;
      const rows = await read();
      return new Promise((ok) => setTimeout(() => ok(rows), SLOW));
    });
    const sync = startSync({ client, store, connect: daemon.connect });
    renderApp(<App store={store} client={client} refresh={sync.refresh} initialRoute={{ screen: "session", root: "sup1", repo: REPO }} />);
    if (others) {
      while (reads < 2) await act(async () => { await vi.advanceTimersByTimeAsync(100); });
      await act(async () => { await vi.advanceTimersByTimeAsync(500); });
      daemon.data.workspaces = [root, at("sup2", "proj2", windowOf("sup2")), at("sup3", "proj3", null)];
      pending = ["sup3"];
      await act(async () => { await vi.advanceTimersByTimeAsync(2000); });
      daemon.data.workspaces = [root, at("sup2", "proj2", windowOf("sup2")), at("sup3", "proj3", windowOf("sup3"))];
      pending = [];
      await act(async () => { await vi.advanceTimersByTimeAsync(SLOW - 2100); });
    } else {
      await act(async () => { await vi.advanceTimersByTimeAsync(1000); });
      expect(screen.queryByTestId("terminal")).toBeNull();
      daemon.data.workspaces = [root];
      pending = [];
      await act(async () => { await vi.advanceTimersByTimeAsync(600); });
      resuming = false;
      await act(async () => { await vi.advanceTimersByTimeAsync(SLOW + 500); });
    }
    expect(screen.getByTestId("terminal").textContent).toBe("sup1");
  });

  it("recovery progress line: counts sessions on the waiting pane and goes once it is ready", async () => {
    vi.useFakeTimers();
    const daemon = new FakeDaemon({ repos: [{ repo_root: REPO, name: "proj" }], sessions: [session], workspaces: [root] });
    const { client, store, sync } = connectDaemon(daemon);
    let live: { resuming: boolean; recovery: { done: number; total: number } | null } = { resuming: true, recovery: { done: 3, total: 6 } };
    const meta = client.meta.bind(client);
    vi.spyOn(client, "meta").mockImplementation(async () => ({ ...await meta(), ...live }));
    renderApp(<App store={store} client={client} refresh={sync.refresh} />);
    await act(async () => { await vi.advanceTimersByTimeAsync(100); });
    expect(screen.getByTestId("recovery-progress").textContent).toBe("Reopening sessions, 3 of 6");
    live = { resuming: false, recovery: null };
    await act(async () => { await vi.advanceTimersByTimeAsync(1000); });
    expect(paneWaits()).toBe(false);
    expect(screen.queryByTestId("recovery-progress")).toBeNull();
  });

  it.each([false, true])("shows from the first read once recovery ends (daemon changed: %s)", async (changed) => {
    vi.useFakeTimers();
    const old = { ...root, agents: root.agents?.map((a) => ({ ...a, window: windowOf("old") })) };
    const daemon = new FakeDaemon({ repos: [{ repo_root: REPO, name: "proj" }], sessions: [session], workspaces: [old] });
    const { client, store, sync } = connectDaemon(daemon);
    await act(async () => { await vi.advanceTimersByTimeAsync(100); });
    await sync.idle();
    daemon.data.workspaces = [root];
    const meta = client.meta.bind(client);
    let resuming = true;
    let pidOffset = 0;
    vi.spyOn(client, "meta").mockImplementation(async () => {
      const got = await meta();
      return { ...got, resuming, pid: got.pid + pidOffset };
    });
    renderApp(<App store={store} client={client} refresh={sync.refresh} />);
    await act(async () => { await vi.advanceTimersByTimeAsync(100); });
    expect(store.getState().workspaces).toEqual([old]);
    expect(paneWaits()).toBe(true);
    // Only the first post-recovery read returns; the inbox and subsequent reads never do.
    vi.spyOn(client, "snapshot").mockImplementationOnce(async () => { if (changed) pidOffset = 1; return [root]; }).mockReturnValue(new Promise(() => {}));
    vi.spyOn(client, "inbox").mockReturnValue(new Promise(() => {}));
    resuming = false;
    await act(async () => { await vi.advanceTimersByTimeAsync(500); });
    if (changed) expect(paneWaits()).toBe(true);
    else expect(screen.getByTestId("terminal").dataset.target).toBe(windowOf("sup1"));
  });

  it("a slow engine read holds back nothing but the pane, which opens at the startup deadline and discards the pending response", async () => {
    vi.useFakeTimers();
    const daemon = new FakeDaemon({ repos: [{ repo_root: REPO, name: "proj" }], sessions: [session], workspaces: [root] });
    const client = daemon.client();
    let resolve!: (rows: Awaited<ReturnType<typeof client.snapshot>>) => void;
    vi.spyOn(client, "snapshot").mockReturnValue(new Promise((ok) => { resolve = ok; }));
    const store = createAppStore();
    store.dispatch({ type: "snapshot", workspaces: [root], inbox: [] });
    renderApp(<App store={store} client={client} initialRoute={{ screen: "session", root: "sup1", repo: REPO }} />);
    await act(async () => { await vi.advanceTimersByTimeAsync(100); });
    // The first screen is up and usable at once, from what the store already has.
    expect(screen.getByRole("complementary", { name: "Sidebar" })).toBeTruthy();
    expect(screen.getByRole("region", { name: "Session" })).toBeTruthy();
    expect(paneWaits()).toBe(true);
    await act(async () => { await vi.advanceTimersByTimeAsync(30000); });
    expect(screen.getByTestId("terminal").textContent).toBe("sup1");
    await act(async () => { resolve([worker]); });
    expect(store.getState().workspaces).toEqual([root]);
    expect(screen.queryByTestId("starting")).toBeNull();
  });

  it.each([false, true])("resume paused: lists the goal and resumes into the session's chat pane (already selected: %s)", async (selected) => {
    const daemon = new FakeDaemon({ repos: [{ repo_root: REPO, name: "proj" }], sessions: [session, paused], workspaces: [root] });
    const { client, store, sync } = connectDaemon(daemon);
    renderApp(<App store={store} client={client} refresh={sync.refresh} initialRoute={selected ? { screen: "session", root: "sup0", repo: REPO } : { screen: "new" }} />);
    await screen.findByRole("complementary", { name: "Sidebar" });
    if (!selected) fireEvent.click(await within(nav()).findByRole("button", { name: /Paused · 1/ }));
    // waitFor only retries on a throw: a null row would otherwise end the wait early.
    const row = await waitFor(() => {
      const found = nav().querySelector('[data-tree-session="sup0"]')?.closest("li");
      if (!found) throw new Error("the paused session isn't listed yet");
      return found;
    });
    expect(row.textContent).toContain("Refactor the cache");
    // Opened paused, the session says nothing of being paused under it.
    expect(screen.queryByText("This session was paused")).toBeNull();
    fireEvent.click(within(row).getByRole("button", { name: "Resume" }));
    await waitFor(() => expect(daemon.requests.filter((r) => r.method === "POST" && r.path === "/sessions/sup0/continue")).toHaveLength(1));
    await waitFor(() => expect(screen.getByTestId("terminal").textContent).toBe("sup0"));
    expect(JSON.parse(localStorage.getItem(LAST_SESSION_KEY)!)).toEqual({ root: "sup0", repo: REPO });
  });

  it("session was paused: keeps the shown session and offers Reopen after another session pauses it", async () => {
    const daemon = new FakeDaemon({ repos: [{ repo_root: REPO, name: "proj" }], sessions: [session], workspaces: [root] });
    const { client, store, sync } = connectDaemon(daemon);
    renderApp(<App store={store} client={client} refresh={sync.refresh} />);
    await waitFor(() => expect(screen.getByTestId("terminal").textContent).toBe("sup1"));
    expect(screen.queryByText("This session was paused")).toBeNull();
    // Starting fresh in the same checkout pauses the chat currently on screen.
    await client.startSession({ repo: REPO, prompt: "Other work", choice: "p", session_id: "sup1" });
    daemon.data.workspaces = daemon.data.workspaces.map((ws) => ({ ...ws, agents: ws.agents?.filter((a) => a.id !== "sup1") }));
    await sync.refresh();
    const notice = (await screen.findByText("This session was paused")).closest('[role="status"]')! as HTMLElement;
    expect(screen.getByRole("region", { name: "Session" })).toBeTruthy();
    expect(nav().querySelector('[data-tree-session="sup1"]')).toBeTruthy();
    fireEvent.click(within(notice).getByRole("button", { name: "Reopen" }));
    await waitFor(() => expect(daemon.requests.filter((r) => r.method === "POST" && r.path === "/sessions/sup1/continue")).toHaveLength(1));
    await waitFor(() => expect(screen.queryByText("This session was paused")).toBeNull());
    await waitFor(() => expect(screen.getByTestId("terminal").textContent).toBe("sup1"));
  });

  it("a place opens its page: Sessions and Chat each go back to the one last open there, and Settings closes on a second click", async () => {
    const state = { on: true, org: "team", link: "live" as const, me: { sub: "me" },
      conversations: [{ conv: "c_general", type: "channel" as const, name: "general", visibility: "open" as const, state: "active" as const, head: 0, read_seq: 0, version: 1, links: [] }] };
    const daemon = new FakeDaemon({ repos: [{ repo_root: REPO, name: "proj" }], sessions: [session], workspaces: [root], inbox: [],
      chat: { state, messages: { c_general: [] }, threads: {}, pending: [], members: {}, people: [] } });
    const { client, store, sync } = connectDaemon(daemon);
    store.dispatch({ type: "chat_state", state });
    renderApp(<App store={store} client={client} refresh={sync.refresh} initialRoute={{ screen: "chat", conv: "c_general" }} />);
    const place = (name: string) => document.querySelector<HTMLElement>(`[data-place="${name}"]`)!;
    await screen.findByTestId("channel-header");
    await waitFor(() => expect(nav().querySelector('[data-tree-session="sup1"]')).toBeTruthy());

    // Left from the channels page, the place still reopens the chat, not that page.
    fireEvent.click(within(nav()).getByRole("button", { name: "Find or create a channel" }));
    await waitFor(() => expect(screen.queryByTestId("channel-header")).toBeNull());
    fireEvent.click(place("sessions"));
    expect(await screen.findByRole("region", { name: "Session" })).toBeTruthy();
    expect(screen.queryByTestId("channel-header")).toBeNull();
    fireEvent.click(place("chat"));
    expect(await screen.findByTestId("channel-header")).toBeTruthy();
    expect(screen.queryByRole("region", { name: "Session" })).toBeNull();

    const settings = () => within(nav()).getByRole("button", { name: "Settings" });
    fireEvent.click(settings());
    expect(await within(nav()).findByRole("tablist", { name: "Settings" })).toBeTruthy();
    fireEvent.click(settings());
    expect(within(nav()).queryByRole("tablist", { name: "Settings" })).toBeNull();
    expect(screen.getByTestId("channel-header")).toBeTruthy();
  });

  it.each(["a new session", "a new session held for a Git identity", "a resumed session", "a resumed session, with the tour opened since,"])("%s that finishes starting while the person is in the Inbox leaves them there", async (which) => {
    const resumed = which.startsWith("a resumed session");
    const tour = which.includes("tour");
    const daemon = new FakeDaemon({ repos: [{ repo_root: REPO, name: "proj" }], sessions: resumed ? [paused] : [], workspaces: [root], inbox: [] });
    const identity = which.endsWith("identity");
    if (identity) daemon.gitIdentityMissing.add(REPO);
    const fetch = daemon.fetch;
    let answer = () => {};
    const held = new Promise<void>((resolve) => { answer = resolve; });
    let answered = false;
    daemon.fetch = async (input, init) => {
      const path = new URL(String(input)).pathname;
      const post = init?.method === "POST";
      const holds = post && (identity ? /\/git-identity$/ : /\/(sessions|continue)$/).test(path);
      if (holds) await held;
      const got = await fetch(input, init);
      if (holds) answered = true;
      // A start or resume that goes through also warns.
      if (!post || !got.ok || !/\/(sessions|continue)$/.test(path)) return got;
      return new Response(JSON.stringify({ ...await got.json(), notes: [{ text: "! a.md could not be saved", tone: "warn" }] }), { status: got.status, headers: got.headers });
    };
    const { client, store, sync } = connectDaemon(daemon);
    renderApp(<App store={store} client={client} refresh={sync.refresh} initialRoute={{ screen: tour ? "inbox" : "new" }} />);
    if (!resumed) {
      fireEvent.change(await screen.findByLabelText("What should brindle work on?"), { target: { value: "Fix login" } });
      await waitFor(() => expect(screen.getByRole("button", { name: "Send" })).toHaveProperty("disabled", false));
      fireEvent.click(screen.getByRole("button", { name: "Send" }));
      if (identity) {
        const form = await screen.findByRole("region", { name: "Git identity" });
        fireEvent.change(within(form).getByLabelText("Name"), { target: { value: "A Person" } });
        fireEvent.change(within(form).getByLabelText("Email"), { target: { value: "person@example.com" } });
        fireEvent.click(within(form).getByRole("button", { name: "Save and start" }));
      }
    } else {
      fireEvent.click(await screen.findByRole("button", { name: /^Paused/ }));
      fireEvent.click(await screen.findByTestId(`session-resume-${paused.id}`));
    }
    // The tour's first step opens New session itself.
    if (tour) act(openWalkthrough);
    else fireEvent.click(link(/^Inbox/));
    const there = await screen.findByRole("region", { name: tour ? "New session" : "Inbox" });
    await act(async () => { answer(); await held; });
    await waitFor(() => expect(answered).toBe(true));
    if (identity) await waitFor(() => expect(daemon.data.sessions).toHaveLength(1));
    await act(async () => { await sync.refresh(); });
    await waitFor(() => expect(document.querySelector("[data-start-warnings]")).toBeTruthy());
    expect(there.isConnected).toBe(true);
    expect(screen.queryByRole("region", { name: "Session" })).toBeNull();
  });

  /* New session with a prompt and a file in it, whose start (or, first, its Git identity) the engine answers on `answer`. */
  const drafted = async ({ identity = false, refused = false } = {}) => {
    const daemon = new FakeDaemon({ repos: [{ repo_root: REPO, name: "proj" }, { repo_root: OTHER, name: "other" }], sessions: [], workspaces: [root], inbox: [] });
    if (identity) daemon.gitIdentityMissing.add(REPO);
    const fetch = daemon.fetch;
    let answer = () => {};
    const held = new Promise<void>((resolve) => { answer = resolve; });
    let asked = false;
    daemon.fetch = async (input, init) => {
      if (init?.method !== "POST" || !(identity ? /\/git-identity$/ : /\/sessions$/).test(new URL(String(input)).pathname)) return fetch(input, init);
      asked = true;
      await held;
      return refused ? Response.json({ error: { code: "busy", message: "No room to start yet." } }, { status: 503 }) : fetch(input, init);
    };
    const { client, store, sync } = connectDaemon(daemon);
    renderApp(<App store={store} client={client} refresh={sync.refresh} initialRoute={{ screen: "new", repo: REPO }} />);
    const prompt = () => screen.findByLabelText<HTMLTextAreaElement>("What should brindle work on?");
    const send = () => screen.getByRole("button", { name: "Send" });
    fireEvent.change(await prompt(), { target: { value: "Fix login" } });
    fireEvent.change(screen.getByTestId("new-session-files"), { target: { files: [new File(["hi"], "spec.md")] } });
    await screen.findByTestId("attachment-chip");
    await waitFor(() => expect(send()).toHaveProperty("disabled", false));
    const wasAsked = () => waitFor(() => expect(asked).toBe(true));
    const saveAndStart = async () => {
      fireEvent.click(send());
      const form = await screen.findByRole("region", { name: "Git identity" });
      fireEvent.change(within(form).getByLabelText("Name"), { target: { value: "A Person" } });
      fireEvent.change(within(form).getByLabelText("Email"), { target: { value: "person@example.com" } });
      fireEvent.click(within(form).getByRole("button", { name: "Save and start" }));
      await wasAsked();
    };
    return { daemon, prompt, send, saveAndStart, asked: wasAsked, answer: () => act(async () => { answer(); await held; }) };
  };

  const press = async (name: RegExp, within_: () => HTMLElement = () => document.body) =>
    fireEvent.click(await within(within_()).findByRole("button", { name }));
  const railLibrary = () => press(/^Library/, () => screen.getByTestId("place-rail"));
  const inboxShown = () => screen.findByRole("region", { name: "Inbox" });
  type Ctx = { daemon: FakeDaemon; store: ReturnType<typeof createAppStore> };
  /* The Library over the page showing `testId`, then Esc: that page again, as it was. */
  const escBackTo = async (testId: string) => {
    const shown = await screen.findByTestId(testId);
    // The page can be found as it is drawn, before the effects that listen for keys have run.
    await act(async () => {});
    /* ⌘L: a visual fills the window, with no rail to click. Esc follows at once, before anything re-renders,
       so what was listening on the covered page is still ahead of the app's own Esc. */
    act(() => { fireEvent.keyDown(window, { key: "l", metaKey: true }); });
    screen.getByRole("navigation", { name: "Library" });
    await act(async () => { fireEvent.keyDown(window, { key: "Escape" }); });
    await waitFor(() => expect(screen.queryByRole("navigation", { name: "Library" })).toBeNull());
    expect(screen.getByTestId(testId)).toBe(shown);
    expect(shown.closest("[hidden]")).toBeNull();
  };

  it.each([
    ["a plan opened from a thread, to that thread, which reads nothing while covered", { screen: "chat", conv: "c_general", thread: 1 } as const, async ({ daemon, store }: Ctx) => {
      const focus = vi.spyOn(document, "hasFocus").mockReturnValue(true);
      // Wide enough for the channel and its thread side by side.
      const width = window.innerWidth;
      window.innerWidth = 1400;
      onTestFinished(() => { focus.mockRestore(); window.innerWidth = width; });
      const thread = await screen.findByTestId("thread-panel");
      fireEvent.click(await within(thread).findByRole("button", { name: "Cache design" }));
      const back = () => press(/^Back/, () => screen.getByRole("main"));
      // The channel's read marks and the thread's (the fake daemon keeps only the channel's in chatReads).
      const reads = () => daemon.requests.filter((r) => r.method === "PUT" && r.path === "/chat/conversations/c_general/read").map((r) => (r.body as { seq: number }).seq).sort();
      await within(screen.getByRole("main")).findByRole("button", { name: /^Back/ });
      // A channel message and a reply to the thread arrive under the plan.
      await act(async () => {
        const { gen, open, threads } = store.getState().chat;
        for (const [root, opened, seq] of [[undefined, open.c_general.opened, 2], [1, threads[threadKey("c_general", 1)].opened, 3]] as const) {
          store.dispatch({ type: "chat_page", conv: "c_general", root, gen, opened, asked: seq,
            page: { messages: [{ id: `m${seq}`, seq, root, at: 1765238460, by: { kind: "person", sub: "them", device: "d" }, text: "new", kind: "message" }], have: seq, head: seq, more: false } });
        }
      });
      expect(reads()).toEqual([]);
      await back();
      // The same page, not another of its route: what was open or scrolled in it is as it was left.
      expect(await screen.findByTestId("thread-panel")).toBe(thread);
      await waitFor(() => expect(thread.closest("[hidden]")).toBeNull());
      await waitFor(() => expect(reads()).toEqual([2, 3]));
    }],
    ["the Library, on the channel picked in it", { screen: "inbox" } as const, async () => {
      const picker = () => screen.findByRole<HTMLSelectElement>("combobox", { name: "Board channel" });
      await inboxShown();
      await railLibrary();
      fireEvent.change(await picker(), { target: { value: "c_general" } });
      await press(/^Inbox/, nav);
      await inboxShown();
      await railLibrary();
      expect((await picker()).value).toBe("c_general");
    }],
    ["an indexed doc, to the session's Inbox it was opened from", { screen: "inbox", session: "sup1" } as const, async () => {
      await press(/Privacy notes/);
      await screen.findByText("Account terms.");
      fireEvent.click(screen.getByTestId("visual-back"));
      expect((await screen.findByRole<HTMLSelectElement>("combobox", { name: "Filter Inbox by session" })).value).toBe("sup1");
    }],
    ["the Library's Back names the place it goes to", { screen: "inbox" } as const, async () => {
      await inboxShown();
      await railLibrary();
      await press(/^← Inbox$/, nav);
      expect(await inboxShown()).toBeTruthy();
    }],
    ["the Library, on the view it was left on", { screen: "inbox" } as const, async () => {
      await inboxShown();
      await railLibrary();
      await press(/^In review/, nav);
      await press(/^Inbox/, nav);
      await inboxShown();
      await railLibrary();
      expect((await within(nav()).findByRole("button", { name: /^In review/ })).getAttribute("aria-current")).toBe("page");
    }],
    ["Settings over the Library closes to it, and it to the page under it", { screen: "inbox" } as const, async () => {
      await inboxShown();
      await railLibrary();
      await press(/^Settings$/, nav);
      await within(nav()).findByRole("tablist", { name: "Settings" });
      await press(/^Settings$/, nav);
      await within(nav()).findByRole("navigation", { name: "Library" });
      await press(/^← Inbox$/, nav);
      expect(await inboxShown()).toBeTruthy();
    }],
    ["Esc on the Library over a session's changes, to the changes", { screen: "session", repo: REPO, root: "sup1", sheet: { kind: "changes" } } as const, async () => {
      await escBackTo("session-changes");
    }],
    ["Esc on the Library over a session's visual, to that visual", { screen: "session", repo: REPO, root: "sup1", sheet: { kind: "visual", id: "v_1" } } as const, async () => {
      await escBackTo("visual-reader");
    }],
    // The card is drawn on the body, outside the hidden page, so it has to go itself.
    ["the Library over a person's card, which leaves with its page", { screen: "chat", conv: "c_general" } as const, async () => {
      const message = await screen.findByTestId("message-row");
      const name = await waitFor(() => {
        const button = message.querySelector<HTMLButtonElement>('button[aria-haspopup="dialog"][aria-expanded]');
        expect(button).toBeTruthy();
        return button!;
      });
      fireEvent.click(name);
      await screen.findByTestId("person-card");
      await act(async () => { fireEvent.keyDown(window, { key: "l", metaKey: true }); });
      screen.getByRole("navigation", { name: "Library" });
      expect(screen.queryByTestId("person-card")).toBeNull();
    }],
  ])("goes back to where it was opened: %s", async (_, initial, steps) => {
    const state = { on: true, org: "team", link: "live" as const, me: { sub: "me" },
      conversations: [{ conv: "c_general", type: "channel" as const, name: "general", visibility: "open" as const, state: "active" as const, head: 1, read_seq: 1, version: 1, links: [{ kind: "repo", address: "example/proj", repo_root: REPO }] }] };
    const posted = { id: "m1", seq: 1, at: 1765238400, by: { kind: "person" as const, sub: "me", device: "d" }, text: "the plan", kind: "message" as const,
      library: [{ doc: "lib-1", title: "Cache design", kind: "doc", access: true }] };
    const daemon = new FakeDaemon({ repos: [{ repo_root: REPO, name: "proj" }], sessions: [session], workspaces: [root],
      // A plan, so the Library has a board and its channel picker.
      libraryDocs: initial.screen === "inbox" ?[{ doc_id: "lib-1", title: "Cache design", kind: "design" }] : [],
      inbox: [{ ...question, root_id: "sup1", request_id: "1",
        related: [{ kind: "document", title: "Privacy notes", snippet: "Terms.", target: { kind: "document", id: 12, repo: REPO } }] }],
      chat: { state, messages: { c_general: [posted] }, threads: {}, pending: [], members: {}, people: [] } });
    daemon.visualRows = [{ id: "v_1", session: "sup1", title: "Release flow", by: "supervisor", kind: "visual", rev: 1, answer: null, kept: false, unread: false, created_at: 1765238400 }];
    const { client, store, sync } = connectDaemon(daemon);
    store.dispatch({ type: "account", account: { signed_in: true, subject: "me" } });
    store.dispatch({ type: "chat_state", state });
    Object.assign(client, {
      kbDoc: async () => ({ id: 12, url: null, title: "Privacy notes", text: "Account terms." }),
      chatLibraryLinks: async () => ({ links: posted.library }),
    });
    renderApp(<App store={store} client={client} refresh={sync.refresh} initialRoute={initial} />);
    await steps({ daemon, store });
  });

  it("keeps what reached a covered Inbox new, though the person leaves without going back to it", async () => {
    const daemon = new FakeDaemon({ repos: [{ repo_root: REPO, name: "proj" }], sessions: [session], workspaces: [root], inbox: [] });
    const { client, store, sync } = connectDaemon(daemon);
    renderApp(<App store={store} client={client} refresh={sync.refresh} initialRoute={{ screen: "inbox" }} />);
    await inboxShown();
    await press(/^Settings$/, nav);
    await within(nav()).findByRole("tablist", { name: "Settings" });
    await act(async () => {
      daemon.data.inbox = [{ ...question, root_id: "sup1", request_id: "covered" }];
      daemon.publish("inbox.changed", {});
      await sync.idle();
    });
    await waitFor(() => expect(store.getState().inbox).toHaveLength(1));
    fireEvent.click(nav().querySelector<HTMLElement>('[data-place="sessions"]')!);
    await waitFor(() => expect(screen.queryByTestId("inbox-queue")).toBeNull());
    await press(/^Inbox/, nav);
    expect((await screen.findByTestId("inbox-row")).dataset.new).toBe("true");
  });

  it("a start held for one project doesn't take the draft once it is for another", async () => {
    const { daemon, prompt, send, saveAndStart, answer } = await drafted({ identity: true });
    await saveAndStart();
    fireEvent.click(link(/^Inbox/));
    await screen.findByRole("region", { name: "Inbox" });
    fireEvent.click(link(/^New session/));
    const back = await prompt();
    fireEvent.click(screen.getByRole("button", { name: "Project: proj" }));
    fireEvent.click(within(screen.getByRole("menu", { name: "Project" })).getByRole("menuitemradio", { name: /^other/ }));
    fireEvent.change(back, { target: { value: "Fix logout" } });
    await answer();
    await waitFor(() => expect(send()).toHaveProperty("disabled", false));
    expect(daemon.requests.filter((r) => r.method === "POST" && r.path === "/sessions")).toHaveLength(1);   // the one refused for the identity
    expect(back.value).toBe("Fix logout");
    expect(screen.getByTestId("attachment-chip")).toBeTruthy();
  });

  it("a project picked in New session is still picked after the Inbox, with nothing written yet", async () => {
    const daemon = new FakeDaemon({ repos: [{ repo_root: REPO, name: "proj" }, { repo_root: OTHER, name: "other" }], sessions: [], workspaces: [root], inbox: [] });
    const { client, store, sync } = connectDaemon(daemon);
    renderApp(<App store={store} client={client} refresh={sync.refresh} initialRoute={{ screen: "new", repo: REPO }} />);
    const project = () => screen.findByRole("button", { name: /^Project: / });
    const first = (await project()).getAttribute("aria-label");
    fireEvent.click(await project());
    fireEvent.click(within(screen.getByRole("menu", { name: "Project" })).getAllByRole("menuitemradio").find((el) => el.getAttribute("aria-checked") === "false")!);
    const picked = (await project()).getAttribute("aria-label");
    expect(picked).not.toBe(first);
    fireEvent.click(link(/^Inbox/));
    await screen.findByRole("region", { name: "Inbox" });
    fireEvent.click(document.querySelector<HTMLElement>('[data-place="sessions"]')!);
    expect((await project()).getAttribute("aria-label")).toBe(picked);
  });

  it("a held start that went through leaves an empty draft", async () => {
    const { daemon, prompt, saveAndStart, answer } = await drafted({ identity: true });
    await saveAndStart();
    // Given while the identity is being saved, and too big to take: the start goes on without it, and says so.
    const tooBig = new File(["x"], "gone.pdf");
    Object.defineProperty(tooBig, "size", { value: 11 * 1024 * 1024 });
    fireEvent.change(screen.getByTestId("new-session-files"), { target: { files: [tooBig] } });
    fireEvent.click(link("Settings"));
    await within(nav()).findByRole("tablist", { name: "Settings" });
    await answer();
    await waitFor(() => expect(daemon.data.sessions).toHaveLength(1));
    expect(document.querySelector("[data-start-warnings]")?.textContent).toContain("gone.pdf");
    fireEvent.click(link("Settings"));
    await waitFor(async () => expect((await prompt()).value).toBe(""));
    expect(screen.queryByTestId("attachment-chip")).toBeNull();
  });

  it("the Inbox stands alone: the lists are hidden there and come back as they were, on the same session and channel", async () => {
    const state = { on: true, link: "live" as const, org: "org_a", me: { sub: "u_me" },
      conversations: [{ conv: "c_general", type: "channel" as const, name: "general", visibility: "open" as const }] };
    const daemon = new FakeDaemon({ repos: [{ repo_root: REPO, name: "proj" }], sessions: [session, paused], workspaces: [root], inbox: [],
      chat: { state, messages: {}, threads: {}, pending: [], members: {}, people: [], requests: [] } });
    const { client, store, sync } = connectDaemon(daemon);
    renderApp(<App store={store} client={client} refresh={sync.refresh} />);
    await screen.findByRole("region", { name: "Session" });
    const panel = screen.getByTestId("side-panel");
    const alone = () => panel.hasAttribute("data-alone");
    fireEvent.click(within(nav()).getByRole("button", { name: /Paused · 1/ }));
    const sessions = within(nav()).getByRole("navigation", { name: "Sessions" });
    const shown = screen.getByTestId("session-context").textContent;

    fireEvent.click(link(/^Inbox/));
    await screen.findByRole("region", { name: "Inbox" });
    expect(alone()).toBe(true);
    expect(link(/^Sessions/).getAttribute("aria-expanded")).toBe("false");

    fireEvent.click(link(/^Sessions/));
    await screen.findByRole("region", { name: "Session" });
    expect(alone()).toBe(false);
    expect(within(nav()).getByRole("navigation", { name: "Sessions" })).toBe(sessions);
    expect(treeSession("sup0")).toBeTruthy();
    expect(screen.getByTestId("session-context").textContent).toBe(shown);

    fireEvent.click(await within(nav()).findByRole("button", { name: /^Chat/ }));
    fireEvent.click(within(await screen.findByRole("list", { name: "Channels" })).getByRole("button", { name: /general/ }));
    fireEvent.click(link(/^Inbox/));
    await screen.findByRole("region", { name: "Inbox" });
    expect(alone()).toBe(true);
    expect(link(/^Chat/).getAttribute("aria-expanded")).toBe("false");
    fireEvent.click(link(/^Chat/));
    await waitFor(() => expect(alone()).toBe(false));
    expect(screen.queryByRole("region", { name: "Inbox" })).toBeNull();
    expect(within(screen.getByRole("list", { name: "Channels" })).getByRole("button", { name: /general/ }).getAttribute("aria-current")).toBeTruthy();

    // Chat switched off for the team while the conversation was open.
    act(() => store.dispatch({ type: "chat_state", state: { on: false, why_off: "chat_off", org: "org_a", was_on: true, conversations: [] } }));
    expect((await screen.findByTestId("channel-view")).getAttribute("data-state")).toBe("off");
    for (const over of [null, /^Library/]) {
      fireEvent.click(link(/^Inbox/));
      await screen.findByRole("region", { name: "Inbox" });
      if (over) fireEvent.click(link(over));
      fireEvent.click(link(/^Chat/));
      await screen.findByRole("region", { name: "Channels" });
      expect(screen.queryByRole("region", { name: "Inbox" })).toBeNull();
    }
  });

  it.each(["went through", "was refused"])("a draft survives a look at the Inbox, and can't be sent again from there while its start is out: one that %s", async (end) => {
    const refused = end === "was refused";
    const { daemon, prompt, send, asked, answer } = await drafted({ refused });
    const inboxAndBack = async () => {
      fireEvent.click(link(/^Inbox/));
      await screen.findByRole("region", { name: "Inbox" });
      fireEvent.click(link(/^New session/));
      return prompt();
    };
    expect((await inboxAndBack()).value).toBe("Fix login");
    expect(screen.getByTestId("attachment-chip")).toBeTruthy();
    await waitFor(() => expect(send()).toHaveProperty("disabled", false));
    fireEvent.click(send());
    await asked();
    const back = await inboxAndBack();
    expect(back.value).toBe("Fix login");
    // The page has all it needs to send by now but for the start that is out.
    await waitFor(() => expect(screen.getByRole("button", { name: /^Session runs on:/ })).toHaveProperty("disabled", false));
    fireEvent.keyDown(back, { key: "Enter", metaKey: true });
    await answer();
    await waitFor(() => expect(send()).toHaveProperty("disabled", false));
    expect(daemon.data.sessions).toHaveLength(refused ? 0 : 1);
    expect(back.value).toBe(refused ? "Fix login" : "");
    expect(screen.queryAllByTestId("attachment-chip")).toHaveLength(refused ? 1 : 0);
    if (refused) expect(screen.getByRole("alert")).toBeTruthy();
  });

  it("keeps a refused Git identity save with the draft after the composer remounts", async () => {
    const { prompt, saveAndStart, answer } = await drafted({ identity: true, refused: true });
    await saveAndStart();
    fireEvent.click(link(/^Inbox/));
    await screen.findByRole("region", { name: "Inbox" });
    fireEvent.click(link(/^New session/));
    const back = await prompt();
    await answer();
    expect(await screen.findByRole("region", { name: "Git identity" })).toBeTruthy();
    expect(await screen.findByRole("alert")).toBeTruthy();
    expect(back.value).toBe("Fix login");
  });

  it("restores page and terminal scroll after Settings, navigates with shortcuts and scopes a paused session's goal", async () => {
    const daemon = new FakeDaemon({ repos: [{ repo_root: REPO, name: "proj" }], sessions: [session, paused], workspaces: [root, worker], goal });
    const { client, store, sync } = connectDaemon(daemon);
    renderApp(<App store={store} client={client} refresh={sync.refresh} />);
    await screen.findByRole("region", { name: "Session" });

    fireEvent.click(link(/^Inbox/));
    const previousPage = await screen.findByRole("region", { name: "Inbox" });
    const main = screen.getByRole("main");
    main.scrollTop = 180;
    fireEvent.click(link(/^Open Account Usage/));
    await screen.findByTestId("usage");
    expect(main.scrollTop).toBe(0);
    expect(within(main).queryByRole("tablist")).toBeNull();
    expect(within(nav()).getByRole("tablist", { name: "Settings" })).toBeTruthy();
    expect(within(nav()).queryByRole("navigation", { name: "Sessions" })).toBeNull();
    expect(within(nav()).queryByRole("region", { name: "Session context" })).toBeNull();
    const accountTab = within(nav()).getByRole("tab", { name: "Account" });
    fireEvent.keyDown(accountTab, { key: "ArrowDown" });
    expect(document.activeElement).toBe(screen.getByRole("tab", { name: "Usage" }));
    expect(screen.getByRole("tab", { name: "Usage" }).getAttribute("aria-selected")).toBe("true");
    fireEvent.keyDown(document.activeElement!, { key: "ArrowUp" });
    expect(document.activeElement).toBe(accountTab);
    fireEvent.click(screen.getByRole("tab", { name: "Permissions" }));
    fireEvent.click(link(/^Open Account Usage/));
    await waitFor(() => expect(screen.getByRole("tab", { name: "Usage" }).getAttribute("aria-selected")).toBe("true"));
    for (const leave of [() => fireEvent.keyDown(window, { key: "Escape" }), () => fireEvent.click(link("← Inbox"))]) {
      main.scrollTop = 0;
      leave();
      expect(screen.getByRole("region", { name: "Inbox" })).toBe(previousPage);
      expect(main.scrollTop).toBe(180);
      fireEvent.click(link(/^Open Account Usage/));
    }
    fireEvent.keyDown(window, { key: "1", metaKey: true });
    await screen.findByRole("region", { name: "Session" });
    const terminal = screen.getByTestId("terminal");
    const sessionsList = within(nav()).getByRole("navigation", { name: "Sessions" });
    sessionsList.scrollTop = 64;
    terminal.scrollTop = 96;
    fireEvent.click(link(/^Open Account Usage/));
    expect(within(nav()).getByRole("button", { name: "Home" })).toBeTruthy();
    expect(within(nav()).getByRole("button", { name: "Agents" })).toBeTruthy();
    fireEvent.keyDown(window, { key: "Escape" });
    expect(screen.getByTestId("terminal")).toBe(terminal);
    expect(terminal.scrollTop).toBe(96);
    expect(within(nav()).getByRole("navigation", { name: "Sessions" })).toBe(sessionsList);
    expect(sessionsList.scrollTop).toBe(64);
    fireEvent.keyDown(window, { key: "n", metaKey: true });
    await screen.findByRole("region", { name: "New session" });
    fireEvent.click(within(nav()).getByRole("button", { name: /Paused · 1/ }));
    fireEvent.click(treeSession("sup0"));
    await screen.findByTestId("state-card");
    await waitFor(() => expect(daemon.requests.filter((r) => r.path === "/goal").at(-1)?.query).toEqual({ repo: REPO, root: "sup0" }));
    expect(within(nav()).getByTestId("session-context").textContent).toContain(paused.goal);

    daemon.token = "rotated";
    daemon.drop();
    await screen.findByRole("alert");
    const checked = vi.spyOn(client, "meta");
    fireEvent.click(await screen.findByRole("button", { name: "Check again" }));
    await waitFor(() => expect(checked).toHaveBeenCalled());
    await expect(checked.mock.results.at(-1)!.value).rejects.toMatchObject({ status: 401 });
  });

  it("keeps the session's terminal mounted but out of sight on Settings, the Library and a visual", async () => {
    // jsdom loads no Tailwind: an element is out of sight when an ancestor carries the `hidden` class, or the
    // `hidden` attribute with no display utility (e.g. `contents`) that would override it in the real CSS.
    const outOfSight = (el: Element) => {
      for (let n: Element | null = el; n; n = n.parentElement) {
        const classes = n.className?.toString().split(/\s+/) ?? [];
        if (classes.includes("hidden")) return true;
        if (n.hasAttribute("hidden") && !classes.some((c) => /^(contents|flex|grid|block|inline|inline-flex)$/.test(c))) return true;
      }
      return false;
    };
    const daemon = new FakeDaemon({ repos: [{ repo_root: REPO, name: "proj" }], sessions: [session], workspaces: [root, worker], goal });
    daemon.visualRows = [{ id: "v_1", session: "sup1", title: "Release flow", by: "supervisor", kind: "visual", rev: 1, answer: null, kept: false, unread: true, created_at: Date.now() / 1000 - 60 }];
    const { client, store, sync } = connectDaemon(daemon);
    renderApp(<App store={store} client={client} refresh={sync.refresh} />);
    await screen.findByRole("region", { name: "Session" });
    // The person's docked shell is open under the session; the session's own pane is the other "terminal".
    fireEvent.click(screen.getByTestId("terminal-toggle"));
    const panel = await screen.findByTestId("terminal-panel");
    expect(outOfSight(panel)).toBe(false);
    const openVisual = async () => {
      fireEvent.click(await screen.findByTestId("visuals-button"));
      fireEvent.click(await within(await screen.findByTestId("visuals-panel")).findByRole("button", { name: /Release flow/ }));
    };
    for (const open of [() => fireEvent.click(link(/^Open Account Usage/)), () => fireEvent.click(screen.getByTestId("library-button")), openVisual]) {
      open();
      await waitFor(() => expect(outOfSight(screen.getByTestId("terminal-panel"))).toBe(true));
      expect(screen.getByTestId("terminal-panel")).toBe(panel);
      fireEvent.keyDown(window, { key: "Escape" });
      await waitFor(() => expect(outOfSight(panel)).toBe(false));
    }
  });

  it.each([
    ["the Library", { screen: "knowledge", view: "docs", doc: "lib-1", design: true }],
    ["a document link", deepLinkRoute("brindle://doc/lib-1", { screen: "inbox" })],
    ["a plan link", deepLinkRoute(`brindle://plan/b/dsl_${"Ab3_-".repeat(8)}xyz`, { screen: "inbox" })],
  ] as const)("a plan opened from %s shows only the reader, with the same Back control", async (entry, route) => {
    const outOfSight = (el: Element) => {
      for (let n: Element | null = el; n; n = n.parentElement) {
        const classes = n.className?.toString().split(/\s+/) ?? [];
        if (classes.includes("hidden") || (n.hasAttribute("hidden") && !classes.some((c) => /^(flex|grid|block)$/.test(c)))) return true;
      }
      return false;
    };
    const scope = { kind: "user", id: "bo" };
    const daemon = new FakeDaemon({ repos: [{ repo_root: REPO, name: "proj" }], sessions: [session], workspaces: [root], inbox: [],
      libraryDocs: [{ doc_id: "lib-1", title: "Workers", kind: "design", design: { folder: { scope, id: "plans" } } }] });
    const plan = { id: "lib-1", session: "", title: "Workers", rev: 1, state: "open" as const, markdown: "", lede: "Workers run here.", sections: [], decisions: [], split: [], queued: 0, created_at: 1 };
    daemon.seedLive("lib-1", { lede: "Workers run here." }, { plan, me: "Bo", author: "Ann" });
    const { client, store, sync } = connectDaemon(daemon);
    // A share link names the design that is also in this account's Library, so it opens as the Library opens it.
    Object.assign(client, { shareLinkDesign: async () => ({ id: "lib-1", title: "Workers" }) });
    renderApp(<App store={store} client={client} refresh={sync.refresh} initialRoute={route} />);
    await screen.findByText("Workers run here.");
    for (const name of ["Sessions", "Library"]) {
      const rail = screen.queryByRole("navigation", { name, hidden: true });
      if (rail) expect(outOfSight(rail)).toBe(true);
    }
    expect(outOfSight(screen.getByRole("complementary", { name: "Sidebar", hidden: true }))).toBe(true);
    const back = screen.getByRole("button", { name: /^Back/ });
    expect(back.textContent).toMatch(/^Back/);
    fireEvent.click(back);
    // A link goes back to where the person was; the Library's own reader goes back to its list.
    if (entry === "the Library") expect(await screen.findByTestId("docs")).toBeTruthy();
    else expect(await screen.findByRole("region", { name: "Inbox" })).toBeTruthy();
  });

  it("library sidebar: the rail's button opens the Library with the sidebar as its navigation, ← Sessions and ⌘L go back, and Settings keeps Agents", async () => {
    const plan = { kind: "plan", reason: "plan awaiting approval", agent_id: "sup1", workspace_id: "proj" };
    const decided = { id: "a".repeat(32), repo_key: "proj", topic: "storage", body: "use sqlite", rationale: "", scope: [], status: "accepted", created_at: 1 };
    const OTHER = "/home/u/other";
    const daemon = new FakeDaemon({ repos: [{ repo_root: REPO, name: "proj" }, { repo_root: OTHER, name: "other" }], sessions: [session], workspaces: [root], inbox: [plan], decisions: [decided] });
    const store = createAppStore();
    const client = daemon.client();
    const sync = startSync({ client, store, connect: daemon.connect });
    renderApp(<App store={store} client={client} refresh={sync.refresh} />);
    const sessionPage = await screen.findByRole("region", { name: "Session" }, { timeout: 4000 });
    // The rail's button: off, with the dot while a design waits on the person.
    const button = await within(screen.getByTestId("place-rail")).findByRole("button", { name: /^Library, 1 needs you/ });
    expect(button.getAttribute("aria-pressed")).toBe("false");
    expect(within(button).getByTestId("library-dot")).toBeTruthy();

    // Pressed: the Library's page, and the sidebar is its navigation in the sessions' place.
    fireEvent.click(button);
    expect(await screen.findByRole("region", { name: "Library" })).toBeTruthy();
    expect(button.getAttribute("aria-pressed")).toBe("true");
    expect(within(nav()).queryByRole("navigation", { name: "Sessions" })).toBeNull();
    const rail = within(nav()).getByRole("navigation", { name: "Library" });
    // Plan navigation comes before Sources. The plans page has neither a tab strip nor a repo picker.
    expect([...rail.querySelectorAll("button")].map((row) => row.textContent?.replace(/^\W+/, "").replace(/\s*\d*$/, ""))).toEqual(["All plans", "Needs you", "Drafting", "In review", "Approved", "Building", "Shipped", "Archived", "Map", "Imported docs", "Decisions", "Kept docs"]);
    expect(within(screen.getByRole("main")).queryByRole("tablist")).toBeNull();
    expect(screen.queryByRole("combobox", { name: "Repo" })).toBeNull();
    // A Source's row counts what it holds, opens today's view of it, and is marked.
    await waitFor(() => expect(within(rail).getByRole("button", { name: /^Decisions/ }).textContent).toContain("1"));
    fireEvent.click(within(rail).getByRole("button", { name: /^Decisions/ }));
    expect(await screen.findByTestId("decisions")).toBeTruthy();
    expect(within(rail).getByRole("button", { name: /^Decisions/ }).getAttribute("aria-current")).toBe("page");
    // The repo picked for a Source stays picked as the sidebar moves to a stage and back.
    const picked = () => screen.getByRole<HTMLSelectElement>("combobox", { name: "Repo" }).value;
    fireEvent.change(screen.getByRole("combobox", { name: "Repo" }), { target: { value: OTHER } });
    fireEvent.click(within(rail).getByRole("button", { name: /^Needs you/ }));
    expect(within(rail).getByRole("button", { name: /^Needs you/ }).getAttribute("aria-current")).toBe("page");
    fireEvent.click(within(rail).getByRole("button", { name: /^Decisions/ }));
    expect(await screen.findByTestId("decisions")).toBeTruthy();
    expect(picked()).toBe(OTHER);
    expect(daemon.requests.filter((r) => r.path === "/decisions").at(-1)?.query).toEqual({ repo: OTHER });

    // ← Sessions: the session as it was left, and the sessions list again.
    fireEvent.click(link("← Sessions"));
    expect(screen.getByRole("region", { name: "Session" })).toBe(sessionPage);
    expect(within(nav()).getByRole("navigation", { name: "Sessions" })).toBeTruthy();
    expect(button.getAttribute("aria-pressed")).toBe("false");

    // Settings has no Library heading or Knowledge entry; Agents sits under "brindle", after General.
    fireEvent.click(link(/^Open Account Usage/));
    expect(within(nav()).queryByRole("button", { name: "Knowledge" })).toBeNull();
    expect(within(nav()).queryByText("Library")).toBeNull();
    expect(screen.getByRole("tab", { name: "General" }).nextElementSibling).toBe(link("Agents"));
    fireEvent.click(link("Agents"));
    expect(await screen.findByRole("region", { name: "Agents" })).toBeTruthy();
    expect(link("Agents").getAttribute("aria-current")).toBe("page");
    // ⌘L from there opens the Library, and ⌘L again goes back to where the person was.
    fireEvent.keyDown(window, { key: "l", metaKey: true });
    expect(await screen.findByRole("region", { name: "Library" })).toBeTruthy();
    fireEvent.keyDown(window, { key: "l", metaKey: true });
    expect(await screen.findByRole("region", { name: "Agents" })).toBeTruthy();
    fireEvent.keyDown(window, { key: "Escape" });
    expect(screen.getByRole("region", { name: "Session" })).toBe(sessionPage);
    sync.stop();
  });

  it("library sidebar stages: shared designs with no Inbox card are counted from their own review state, and a stage row lists what it counted", async () => {
    const plan = { kind: "question", reason: "has a question", agent_id: "sup1", workspace_id: "proj" };
    const libraryDocs = [
      { doc_id: "a1", title: "Waiting on sam", updated_at: 30, design: { rev: 1, ready: false, reviewers: [{ sub: "sam", required: true }], sign_offs: [] } },
      { doc_id: "a2", title: "All signed", updated_at: 20, design: { rev: 1, ready: true, reviewers: [{ sub: "sam", required: true }], sign_offs: [{ sub: "sam", rev: 1 }] } },
      { doc_id: "a3", title: "Personal note", updated_at: 10 },
      { doc_id: "a4", title: "Asked of me", updated_at: 40, design: { rev: 1, ready: false, reviewers: [{ sub: "me", required: true }], sign_offs: [] } },
    ];
    const asked = { kind: "review_requested", reason: "Review requested", doc: "a4" };
    // The stage's designs are read from the list: the person picked List (the Library opens on its board otherwise).
    localStorage.setItem("brindle.library.view", "list");
    const daemon = new FakeDaemon({ repos: [{ repo_root: REPO, name: "proj" }], sessions: [session], workspaces: [root], inbox: [plan, asked], libraryDocs });
    const store = createAppStore();
    const client = daemon.client();
    const sync = startSync({ client, store, connect: daemon.connect });
    renderApp(<App store={store} client={client} refresh={sync.refresh} />);
    await screen.findByRole("region", { name: "Session" }, { timeout: 4000 });
    fireEvent.click(screen.getByTestId("library-button"));
    const rail = await within(nav()).findByRole("navigation", { name: "Library" });
    // a4 waits on the person and is still in review; the unrelated question isn't a Library design; a3 is a draft.
    await waitFor(() => expect(within(rail).getByRole("button", { name: /^In review/ }).textContent).toContain("2"));
    expect(within(rail).getByRole("button", { name: /^Approved/ }).textContent).toContain("1");
    expect(within(rail).getByRole("button", { name: /^Needs you/ }).textContent).toContain("1");
    expect(within(rail).getByRole("button", { name: /^Drafting/ }).textContent).toContain("1");
    expect(within(rail).getByRole("button", { name: /^All plans/ }).textContent).toContain("4");
    // Choosing a stage opens the Library narrowed to it, and they are the designs its count counted.
    const listed = () => [...screen.getByTestId("docs").querySelectorAll("li[data-doc]")].map((li) => li.getAttribute("data-doc"));
    fireEvent.click(within(rail).getByRole("button", { name: /^In review/ }));
    expect(within(rail).getByRole("button", { name: /^In review/ }).getAttribute("aria-current")).toBe("page");
    await waitFor(() => expect(listed()).toEqual(["a4", "a1"]));
    fireEvent.click(within(rail).getByRole("button", { name: /^Needs you/ }));
    await waitFor(() => expect(listed()).toEqual(["a4"]));
    sync.stop();
  });

  it("F-library-rules-6: one Library open reads its designs, folders and each design's record once for the rail and the board, and a burst of a plan's changes reads them again once", async () => {
    const libraryDocs = [
      { doc_id: "a1", title: "Waiting on sam", updated_at: 30, design: { rev: 1, ready: false, reviewers: [{ sub: "sam", required: true }], sign_offs: [] } },
      { doc_id: "a2", title: "All signed", updated_at: 20, design: { rev: 1, ready: true, reviewers: [{ sub: "sam", required: true }], sign_offs: [{ sub: "sam", rev: 1 }] } },
    ];
    const daemon = new FakeDaemon({ repos: [{ repo_root: REPO, name: "proj" }], sessions: [session], workspaces: [root], inbox: [], libraryDocs });
    const store = createAppStore();
    const client = daemon.client();
    const sync = startSync({ client, store, connect: daemon.connect });
    renderApp(<App store={store} client={client} refresh={sync.refresh} />);
    await screen.findByRole("region", { name: "Session" }, { timeout: 4000 });
    const reads = () => {
      const n: Record<string, number> = {};
      for (const r of daemon.requests) if (r.method === "GET" && /^\/(analysis-docs|library\/folders)/.test(r.path)) n[r.path] = (n[r.path] ?? 0) + 1;
      return n;
    };
    fireEvent.click(screen.getByTestId("library-button"));
    await waitFor(() => expect(screen.getByTestId("library-board").querySelectorAll("[data-card]")).toHaveLength(2));
    await waitFor(() => expect(reads()).toMatchObject({ "/analysis-docs/a1": 1, "/analysis-docs/a2": 1 }));
    expect(reads()).toMatchObject({ "/analysis-docs": 1, "/library/folders": 1, "/analysis-docs/a1": 1, "/analysis-docs/a2": 1 });
    // A plan changed, in one burst of events: both read the list again, once between them and once for the
    // burst, and never keep the answer from before.
    // The clock is held over the burst, so a busy machine can't space its events past the settle time.
    vi.useFakeTimers({ toFake: ["setTimeout", "clearTimeout", "Date"] });
    for (const id of [9, 10, 11, 12]) {
      await act(async () => {
        store.dispatch({ type: "stream", message: { type: "event", id, ts: id, kind: "visual.plan_changed", root_id: "sup1", repo_root: null, agent_id: null, workspace_id: null, task_id: null, payload: {} } });
        await vi.advanceTimersByTimeAsync(10);
      });
    }
    await act(async () => { await vi.advanceTimersByTimeAsync(PLAN_EVENTS_SETTLE_MS); });
    vi.useRealTimers();
    await waitFor(() => expect(reads()).toMatchObject({ "/analysis-docs": 2, "/analysis-docs/a1": 2, "/analysis-docs/a2": 2 }));
    await act(() => new Promise((settled) => window.setTimeout(settled, PLAN_EVENTS_SETTLE_MS)));
    await flush();
    expect(reads()).toMatchObject({ "/analysis-docs": 2, "/analysis-docs/a1": 2, "/analysis-docs/a2": 2 });
    vi.useFakeTimers({ toFake: ["setTimeout", "clearTimeout", "Date"] });
    await act(async () => {
      store.dispatch({ type: "stream", message: { type: "event", id: 13, ts: 13, kind: "visual.plan_changed", root_id: "sup1", repo_root: null, agent_id: null, workspace_id: null, task_id: null, payload: { doc_id: "a2" } } });
    });
    await act(async () => { await vi.advanceTimersByTimeAsync(PLAN_EVENTS_SETTLE_MS); });
    vi.useRealTimers();
    await waitFor(() => expect(reads()).toMatchObject({ "/analysis-docs": 3, "/analysis-docs/a1": 2, "/analysis-docs/a2": 3 }));
    sync.stop();
  });

  it("project settings: opens from a repo's sidebar heading and from Settings' link, and a shell opened there starts in that repo", async () => {
    const OTHER = "/home/u/other";
    const daemon = new FakeDaemon({
      repos: [{ repo_root: REPO, name: "proj" }, { repo_root: OTHER, name: "other" }],
      sessions: [session, { ...session, id: "sup2", workspace_id: "other" }],
      workspaces: [root],
    });
    const { client, store, sync } = connectDaemon(daemon);
    renderApp(<App store={store} client={client} refresh={sync.refresh} initialRoute={{ screen: "new" }} />);
    // The keyboard shortcut still targets the selected repo while the session-only button is hidden.
    await screen.findByRole("complementary", { name: "Sidebar" });
    fireEvent.click(await within(nav()).findByRole("button", { name: "Project settings for other" }));
    await screen.findByRole("region", { name: "Project settings" });
    expect(screen.getByRole("tab", { name: "Project" }).getAttribute("aria-selected")).toBe("true");
    expect(screen.getByRole("combobox", { name: "Repo" })).toHaveProperty("value", OTHER);
    expect(screen.queryByTestId("terminal-toggle")).toBeNull();
    fireEvent.keyDown(window, { key: "`", ctrlKey: true });
    await waitFor(() => expect(daemon.shells.map((s) => s.cwd)).toEqual([OTHER]));
    // Settings (opened from the profile) has a Project tab on the current session's repo (here the second), with a picker for the others.
    localStorage.setItem(LAST_SESSION_KEY, JSON.stringify({ root: "sup2", repo: OTHER }));
    fireEvent.click(link(/^Open Account Usage/));
    fireEvent.click(await screen.findByRole("tab", { name: "Project" }));
    await screen.findByRole("region", { name: "Project settings" });
    expect(screen.getByRole("combobox", { name: "Repo" })).toHaveProperty("value", OTHER);
    fireEvent.change(screen.getByRole("combobox", { name: "Repo" }), { target: { value: REPO } });
    await waitFor(() => expect(screen.getByRole("combobox", { name: "Repo" })).toHaveProperty("value", REPO));
  });

  it("inbox: a notice is marked read right on its row, at once; Open session opens the session with nothing over it", async () => {
    const notice = { kind: "org_notice", reason: "Reviewer profiles now default to reviewer-codex.", detail: "admin", notice_id: "n-18" };
    const daemon = new FakeDaemon({ repos: [{ repo_root: REPO, name: "proj" }], sessions: [session], workspaces: [root, worker], inbox: [notice, question], goal });
    const { client, store, sync } = connectDaemon(daemon);
    renderApp(<App store={store} client={client} refresh={sync.refresh} initialRoute={{ screen: "inbox" }} />);
    const row = (kind: string) => document.querySelector<HTMLElement>(`[data-testid="inbox-row"][data-kind="${kind}"]`);
    await waitFor(() => expect(row("org_notice")).toBeTruthy());
    const posts = () => daemon.requests.filter((r) => r.method === "POST" && r.path.startsWith("/inbox/")).map((r) => r.path);
    // Mark read, on the notice's row: the request goes at once, no moment to undo, and the row is gone.
    fireEvent.click(within(screen.getByTestId("inbox-team")).getByRole("button", { name: /from the team/i }));
    fireEvent.click(within(row("org_notice")!).getByTestId("row-summary"));
    fireEvent.click(within(row("org_notice")!).getByTestId("row-go"));
    await waitFor(() => expect(posts()).toEqual(["/inbox/n-18/read"]));
    await waitFor(() => expect(row("org_notice")).toBeNull());
    // Open session on the question's row (open first, as what waits): the supervisor's pane, and nothing over it.
    fireEvent.click(await within(row("question")!).findByTestId("open-session"));
    expect(await screen.findByRole("region", { name: "Session" })).toBeTruthy();
    await waitFor(() => expect(screen.getByTestId("terminal").textContent).toBe("sup1"));
    expect(screen.queryByRole("dialog")).toBeNull();
    expect(screen.queryByRole("status")).toBeNull();
  });

  it("lands on the session kept from last time, else the first live one, else the composer", async () => {
    const repos = [{ repo_root: REPO, name: "proj" }];
    const sessions = { [REPO]: [session, paused] };
    expect(landing(repos, sessions, { root: "sup0", repo: REPO })).toEqual({ screen: "session", root: "sup0", repo: REPO, agent: "sup0" });
    expect(landing(repos, sessions, { root: "gone", repo: REPO })).toEqual({ screen: "session", root: "sup1", repo: REPO, agent: "sup1" });
    expect(landing(repos, { [REPO]: [paused] }, null)).toEqual({ screen: "new" });

    // Nothing running and nothing kept: the calm empty state, with the composer.
    const daemon = new FakeDaemon({ repos, sessions: [paused], workspaces: [root] });
    const { client, store, sync } = connectDaemon(daemon);
    renderApp(<App store={store} client={client} refresh={sync.refresh} />);
    expect(await screen.findByRole("region", { name: "New session" })).toBeTruthy();
    expect(await screen.findByLabelText("What should brindle work on?")).toBeTruthy();
    expect(screen.queryByRole("region", { name: "Session" })).toBeNull();
  });

  it("a session started from the composer on a first launch opens running, not paused (#216)", async () => {
    // A first launch: a project just picked, nothing ever run in it. The engine says the new supervisor
    // exists only with agent.status (it has no event of its own), and nothing else happens on the bus.
    const daemon = new FakeDaemon({ repos: [{ repo_root: REPO, name: "proj" }], sessions: [], workspaces: [{ ...root, agents: [] }] });
    const { client, store, sync } = connectDaemon(daemon);
    renderApp(<App store={store} client={client} refresh={sync.refresh} />);
    expect(await screen.findByRole("region", { name: "New session" })).toBeTruthy();
    fireEvent.change(await screen.findByLabelText("What should brindle work on?"), { target: { value: "Fix the flaky test" } });
    fireEvent.click(screen.getByRole("button", { name: "Send" }));

    // The view opens on the session's live chat: never "paused", never a card offering to Continue it.
    expect(await screen.findByRole("region", { name: "Session" })).toBeTruthy();
    const bar = () => screen.getByTestId("session-bar");
    expect(bar().textContent).not.toContain("paused");
    expect(within(bar()).queryByRole("button", { name: "Continue" })).toBeNull();
    await waitFor(() => expect(screen.getByTestId("terminal").textContent).toBe("new1"));
    expect(screen.getByTestId("surface-title").querySelector('[data-role="supervisor"]')).toBeTruthy();
    expect(screen.queryByTestId("state-card")).toBeNull();
    expect(within(bar()).getByRole("button", { name: "Pause" })).toBeTruthy();
    // Nothing was paused for it either.
    expect(daemon.requests.some((r) => r.path.endsWith("/pause"))).toBe(false);
  });

  it("shows a new session's terminal from its launch's pane event, before any snapshot lists the session", async () => {
    const daemon = new FakeDaemon({ repos: [{ repo_root: REPO, name: "proj" }], sessions: [], workspaces: [{ ...root, agents: [] }] });
    const { client, store, sync } = connectDaemon(daemon);
    renderApp(<App store={store} client={client} refresh={sync.refresh} initialRoute={{ screen: "new", repo: REPO }} />);
    const prompt = await screen.findByLabelText("What should brindle work on?");
    await act(async () => { await sync.idle(); });
    // Every snapshot from here on is held back: only the event can say where the new session is.
    const snapshot = client.snapshot.bind(client);
    let release!: () => void;
    const held = new Promise<void>((resolve) => { release = resolve; });
    vi.spyOn(client, "snapshot").mockImplementation(async () => { await held; return snapshot(); });
    const pane = () => within(screen.getByRole("region", { name: "Session" }));
    try {
      fireEvent.change(prompt, { target: { value: "Fix the flaky test" } });
      fireEvent.click(screen.getByRole("button", { name: "Send" }));
      await waitFor(() => expect(pane().getByTestId("state-card").dataset.kind).toBe("starting"));
      expect(store.getState().workspaces.flatMap((ws) => ws.agents ?? []).some((a) => a.id === "new1")).toBe(false);

      const launched = daemon.data.workspaces.flatMap((ws) => ws.agents ?? []).find((a) => a.id === "new1")!;
      await act(async () => {
        daemon.publish("agent.pane_registered", {
          root_id: "new1", agent_id: "new1", workspace_id: "proj", repo_root: REPO,
          payload: { window: launched.window, tmux_server: launched.tmux_server, row: { ...root, agents: [launched] } },
        });
      });
      await waitFor(() => expect(pane().getByTestId("terminal").textContent).toBe("new1"));
      expect(pane().queryByTestId("state-card")).toBeNull();
    } finally {
      release();
      sync.stop();
    }
  });

  it("tells the engine once when a new session's terminal attaches, with the click that started it", async () => {
    // A session runs here that the composer hasn't heard of: its start meets a conflict, answered at once
    // with a new session in its own worktree (the fake's: its checkout listed already).
    const daemon = new FakeDaemon({ repos: [{ repo_root: REPO, name: "proj" }], sessions: [],
      workspaces: [{ ...root, agents: [] }, { ...root, id: "proj/session-2", agents: [] }] });
    const fetchThrough = daemon.fetch;
    let release!: () => void;
    const answered = new Promise<void>((resolve) => { release = resolve; });
    let firstAsked!: () => void;
    const asked = new Promise<void>((resolve) => { firstAsked = resolve; });
    let starts = 0;
    // The first start's answer waits, so the second request (the conflict's answer) goes at a later time than the click.
    const client = new DaemonClient({ baseUrl: BASE_URL, token: TOKEN, connect: daemon.connect, fetch: async (input, init) => {
      if (init?.method === "POST" && new URL(String(input)).pathname === "/v1/sessions" && starts++ === 0) {
        firstAsked();
        await answered;
      }
      return fetchThrough(input, init);
    } });
    const { store, sync } = connectDaemon(daemon, client);
    renderApp(<App store={store} client={client} refresh={sync.refresh} initialRoute={{ screen: "new", repo: REPO }} />);
    const prompt = await screen.findByLabelText("What should brindle work on?");
    await act(async () => { await sync.idle(); });
    daemon.data.sessions = [session];
    const attachedWords = () => daemon.requests.filter((r) => r.method === "POST" && r.path === "/sessions/attached").map((r) => r.body);
    try {
      fireEvent.change(prompt, { target: { value: "Fix the flaky test" } });
      const clock = vi.spyOn(Date, "now").mockReturnValue(1_000_000);
      fireEvent.click(screen.getByRole("button", { name: "Send" }));
      await asked;
      clock.mockRestore();
      release();
      const pane = () => within(screen.getByRole("region", { name: "Session" }));
      await waitFor(() => expect(pane().getByTestId("terminal").textContent).toBe("new1"));
      expect(daemon.requests.filter((r) => r.method === "POST" && r.path === "/sessions")).toHaveLength(2);
      expect(attachedWords()).toEqual([]);
      fireEvent.click(pane().getByTestId("terminal-attached"));
      fireEvent.click(pane().getByTestId("terminal-attached"));
      await waitFor(() => expect(attachedWords()).toHaveLength(1));
      expect(attachedWords()[0]).toMatchObject({ root: "new1", clicked: 1000 });
    } finally {
      release();
      sync.stop();
    }
  });

  it("a file that could not be saved is said in the opened session", async () => {
    const daemon = new FakeDaemon({ repos: [{ repo_root: REPO, name: "proj" }], workspaces: [root], sessions: [] });
    const client = new DaemonClient({ baseUrl: BASE_URL, token: TOKEN, connect: daemon.connect, fetch: async (input, init) => {
      const answer = await daemon.fetch(input, init);
      if (init?.method !== "POST" || new URL(String(input)).pathname !== "/v1/sessions") return answer;
      return new Response(JSON.stringify({ ...await answer.json(), notes: [{ text: "! a.md could not be saved", tone: "warn" }] }), { status: answer.status, headers: answer.headers });
    } });
    const { store, sync } = connectDaemon(daemon, client);
    renderApp(<App store={store} client={client} refresh={sync.refresh} initialRoute={{ screen: "new", repo: REPO }} />);
    try {
      await screen.findByLabelText("What should brindle work on?");
      await waitFor(() => expect(screen.getByRole("button", { name: "Send" })).toHaveProperty("disabled", false));
      fireEvent.click(screen.getByRole("button", { name: "Send" }));
      await screen.findByRole("region", { name: "Session" });
      expect(document.querySelector("[data-start-warnings]")).toBeTruthy();
    } finally {
      sync.stop();
    }
  });

  it.each(["running", "exited"])("keeps a newly launched pane starting until its own window arrives (%s)", async (registered) => {
    const daemon = new FakeDaemon({
      repos: [{ repo_root: REPO, name: "proj" }, { repo_root: OTHER, name: "other" }],
      sessions: [{ ...paused, workspace_id: "other" }],
      workspaces: [{ ...root, agents: [] }, { ...root, id: "other", path: OTHER, agents: [] }],
    });
    daemon.holdLaunch = true;
    const { client, store, sync } = connectDaemon(daemon);
    renderApp(<App store={store} client={client} refresh={sync.refresh} initialRoute={{ screen: "new", repo: REPO }} />);
    const prompt = await screen.findByLabelText("What should brindle work on?");
    await act(async () => { await sync.idle(); });
    expect(store.getState().synced).toBe(true);

    const snapshot = client.snapshot.bind(client);
    let releaseEarly!: () => void;
    let releaseRegistered!: () => void;
    const early = new Promise<void>((resolve) => { releaseEarly = resolve; });
    const withWindow = new Promise<void>((resolve) => { releaseRegistered = resolve; });
    let readStarted!: () => void;
    const reading = new Promise<void>((resolve) => { readStarted = resolve; });
    vi.spyOn(client, "snapshot").mockImplementationOnce(async () => {
      const rows = await snapshot();
      readStarted();
      await early;
      return rows;
    }).mockImplementation(async () => {
      await withWindow;
      return snapshot();
    });

    const pane = () => within(screen.getByRole("region", { name: "Session" }));
    const expectStarting = () => {
      expect(pane().getByTestId("state-card").dataset.kind).toBe("starting");
      expect(pane().getByTestId("session-status").dataset.state).toBe("starting");
    };
    try {
      fireEvent.change(prompt, { target: { value: "Fix the flaky test" } });
      fireEvent.click(screen.getByRole("button", { name: "Send" }));
      await reading;
      await act(async () => daemon.finishLaunch());
      // The last applied snapshot belongs to the old view. The launch has answered.
      expectStarting();

      await act(async () => {
        daemon.send({ type: "liveness", agents: { new1: false } });
        releaseEarly();
      });
      // The first snapshot of this root was taken before it had a window.
      expect(store.getState().workspaces.flatMap((ws) => ws.agents ?? []).find((a) => a.id === "new1")?.status).toBe("exited");
      expectStarting();

      if (registered === "exited") {
        // The pane registered and exited between snapshots. Its window is still recorded.
        daemon.data.workspaces = daemon.data.workspaces.map((ws) => ({
          ...ws,
          agents: ws.agents?.map((a) => a.id === "new1" ? { ...a, status: "exited" } : a),
        }));
      }
      await act(async () => { releaseRegistered(); await sync.idle(); });
      if (registered === "exited") {
        expect(pane().getByTestId("state-card").dataset.kind).toBe("ended");
        expect(pane().queryByTestId("terminal")).toBeNull();
      } else {
        expect(pane().getByTestId("terminal").textContent).toBe("new1");
        expect(pane().queryByTestId("state-card")).toBeNull();
      }
    } finally {
      releaseEarly();
      releaseRegistered();
      daemon.finishLaunch();
      sync.stop();
    }
  });

  it.each(["before", "after"])("a session whose status beat its window into the snapshot still opens running, not paused (#216), read %s launch completes", async (readWhen) => {
    // The engine publishes the new chat's status before it records the chat's window: the snapshot that
    // status asks for lists it "exited" with no window, and nothing on the bus says when the window lands.
    const daemon = new FakeDaemon({ repos: [{ repo_root: REPO, name: "proj" }], sessions: [], workspaces: [{ ...root, agents: [] }] });
    daemon.holdLaunch = true;
    const store = createAppStore();
    const client = daemon.client();
    const snapshot = client.snapshot.bind(client);
    let readStarted!: () => void;
    const reading = new Promise<void>((resolve) => { readStarted = resolve; });
    let releaseRead!: () => void;
    const held = new Promise<void>((resolve) => { releaseRead = resolve; });
    vi.spyOn(client, "snapshot").mockImplementation(async (...args) => {
      if (daemon.data.sessions.some((s) => s.id === "new1")) {
        readStarted();
        await held;
      }
      return snapshot(...args);
    });
    const sync = startSync({ client, store, connect: daemon.connect });
    try {
      renderApp(<App store={store} client={client} refresh={sync.refresh} />);
      fireEvent.change(await screen.findByLabelText("What should brindle work on?"), { target: { value: "Fix the flaky test" } });
      await act(async () => { await sync.idle(); });
      fireEvent.click(screen.getByRole("button", { name: "Send" }));
      await reading;
      // A slow read can miss the early row altogether. Exercise both orders without waiting
      // for that transient row in the store: only the running session after the ack matters.
      await act(async () => {
        if (readWhen === "after") daemon.finishLaunch();
        releaseRead();
        await sync.idle();
        if (readWhen === "before") daemon.finishLaunch();
      });

      expect(await screen.findByRole("region", { name: "Session" })).toBeTruthy();
      await waitFor(() => expect(screen.getByTestId("terminal").textContent).toBe("new1"));
      const bar = screen.getByTestId("session-bar");
      expect(bar.textContent).not.toContain("paused");
      expect(within(bar).queryByRole("button", { name: "Continue" })).toBeNull();
      expect(within(bar).getByRole("button", { name: "Pause" })).toBeTruthy();
      expect(screen.queryByTestId("state-card")).toBeNull();
      expect(daemon.requests.some((r) => r.path.endsWith("/pause"))).toBe(false);
    } finally { releaseRead(); daemon.finishLaunch(); sync.stop(); }
  });

  it("says where the sessions failed to load, with a retry, instead of a blank main area", async () => {
    // The engine answers meta and the snapshot but the first GET /repos fails: nothing to land on yet.
    const daemon = new FakeDaemon({ repos: [{ repo_root: REPO, name: "proj" }], sessions: [session], workspaces: [root, worker] });
    let down = true;
    const client = new DaemonClient({
      baseUrl: BASE_URL,
      token: TOKEN,
      fetch: (input, init) => (String(input).endsWith("/v1/repos") && down ? Promise.reject(new TypeError("connection refused")) : daemon.fetch(input, init)),
    });
    const { store, sync } = connectDaemon(daemon, client);
    renderApp(<App store={store} client={client} refresh={sync.refresh} />);
    const failed = await screen.findByTestId("sessions-failed");
    expect(failed.textContent).toContain("connection refused");
    expect(nav().textContent).toContain("connection refused");
    expect(screen.queryByRole("region", { name: "Session" })).toBeNull();
    // Retried, the sessions load and the app lands on the live one.
    down = false;
    fireEvent.click(within(failed).getByRole("button", { name: "Retry" }));
    expect(await screen.findByRole("region", { name: "Session" })).toBeTruthy();
    await waitFor(() => expect(screen.getByTestId("terminal").textContent).toBe("sup1"));
    expect(screen.queryByTestId("sessions-failed")).toBeNull();
  });

  it("runs an old engine's upgrade from the banner in the background: waiting, failed with a retry, then updated", async () => {
    const daemon = new FakeDaemon();
    daemon.data.meta ={ ...daemon.data.meta, engine_version: "0.4.1", api_version: "0.9" };
    daemon.deferUpgrade = true;
    daemon.upgradeFails = true;
    const { client, store, sync } = connectDaemon(daemon);
    renderApp(<App store={store} client={client} refresh={sync.refresh} />);
    const banner = await screen.findByTestId("engine-banner");
    expect(banner.textContent).toContain("is older than this app supports");
    expect(banner.textContent).not.toContain("uv tool upgrade brindle");
    // Started: the button waits, the card follows the run; no terminal anywhere.
    fireEvent.click(screen.getByRole("button", { name: "Upgrade the engine" }));
    await waitFor(() => expect(screen.getByRole("button", { name: "Upgrading…" })).toHaveProperty("disabled", true));
    await waitFor(() => expect(screen.getByTestId("upgrade-card").getAttribute("data-state")).toBe("running"));
    expect(daemon.requests.filter((r) => r.method === "POST" && r.path.startsWith("/engine/")).map((r) => r.path)).toEqual(["/engine/upgrade"]);
    expect(screen.queryByTestId("terminal")).toBeNull();
    // uv fails: the banner offers the retry, the card shows what uv printed.
    daemon.completeUpgrade();
    await waitFor(() => expect(screen.getByTestId("upgrade-card").getAttribute("data-state")).toBe("failed"));
    expect(screen.getByTestId("upgrade-log").textContent).toContain("network unreachable");
    // Retried, it goes through: updated, and the engine is asked again.
    daemon.upgradeFails = false;
    daemon.deferUpgrade = false;
    const checks = daemon.requests.filter((r) => r.path === "/meta").length;
    fireEvent.click(screen.getByRole("button", { name: "Upgrade failed · Retry" }));
    await waitFor(() => expect(screen.getByTestId("upgrade-card").getAttribute("data-state")).toBe("done"));
    expect(screen.getByTestId("upgrade-card").textContent).toContain("Updated.");
    await waitFor(() => expect(daemon.requests.filter((r) => r.path === "/meta").length).toBeGreaterThan(checks));
    // Two jobs of the engine's, no terminal's command.
    expect(daemon.upgrades).toHaveLength(2);
    expect(daemon.actions).toHaveLength(0);
  });

  it("self-repair: an engine that dies comes back without a click: the app keeps reconnecting, and once the shell has restarted it, catches up and clears the banner", async () => {
    const daemon = new FakeDaemon({ repos: [{ repo_root: REPO, name: "proj" }], sessions: [session], workspaces: [root, worker], inbox: [question] });
    const store = createAppStore();
    const client = daemon.client();
    const sync = startSync({ client, store, connect: daemon.connect, backoff: () => 5 });
    renderApp(<App store={store} client={client} refresh={sync.refresh} />);
    expect(await screen.findByRole("region", { name: "Session" }, { timeout: 4000 })).toBeTruthy();
    await waitFor(() => expect(screen.getByTestId("inbox-badge").textContent).toBe("1"));
    expect(screen.queryByTestId("engine-banner")).toBeNull();

    fireEvent.click(link(/^Open Account Usage/));
    fireEvent.click(await screen.findByRole("tab", { name: "About" }));
    const engineSection = screen.getByTestId("engine");
    fireEvent.click(within(engineSection).getByRole("button", { name: /Details/ }));
    expect(within(engineSection).getByTestId("connection").textContent).toBe("daemon · connected");
    expect(screen.queryByTestId("engine-health")).toBeNull();
    expect(within(nav()).queryByTestId("connection")).toBeNull();
    fireEvent.click(within(nav()).getByTestId("inbox-link"));
    await screen.findByRole("region", { name: "Inbox" });

    // The engine dies: the stream drops and nothing answers. The reconnect overlay says so over the
    // Inbox, which stays where it was; no raw banner. The app asks for nothing.
    const before = daemon.requests.length;
    daemon.die();
    await waitFor(() => expect(screen.getByTestId("reconnecting")).toBeTruthy(), { timeout: 3000 });
    expect(screen.getByRole("region", { name: "Inbox" })).toBeTruthy();
    expect(screen.queryByTestId("engine-health")).toBeNull();
    // It keeps trying on its own (the shell starts the daemon again on the next attempt).
    await waitFor(() => expect(daemon.sockets.filter((s) => s.closed).length).toBeGreaterThan(2));
    expect(store.getState().connection).not.toBe("open");
    // Nothing was clicked: the snapshot and inbox are still what the dead engine left.
    expect(screen.getByTestId("inbox-badge").textContent).toBe("1");

    // Back, as a new process: the stream opens, the snapshot and inbox are fetched afresh and the engine is
    // checked again, with no click, and the banner goes. The inbox answered meanwhile shows the new state.
    daemon.data.inbox = [];
    daemon.revive();
    await waitFor(() => expect(store.getState().connection).toBe("open"));
    await waitFor(() => expect(screen.queryByTestId("reconnecting")).toBeNull());
    expect(screen.queryByTestId("engine-banner")).toBeNull();
    await waitFor(() => expect(screen.queryByTestId("inbox-badge")).toBeNull());
    fireEvent.click(link(/^Open Account Usage/));
    fireEvent.click(await screen.findByRole("tab", { name: "About" }));
    fireEvent.click(within(screen.getByTestId("engine")).getByRole("button", { name: /Details/ }));
    expect(within(screen.getByTestId("engine")).getByTestId("connection").textContent).toBe("daemon · connected");
    const after = daemon.requests.slice(before).filter((r) => r.method === "GET").map((r) => r.path);
    expect(after).toContain("/snapshot");
    expect(after).toContain("/inbox");
    expect(after).toContain("/meta");
    fireEvent.click(link("Library"));
    expect(await screen.findByRole("region", { name: "Library" })).toBeTruthy();
    expect(screen.queryByRole("alert")).toBeNull();
  });

  it("engine restart: the last screen stays under a calm reconnect overlay, a next step after a long wait, then the normal screen once the new engine has its sessions back", async () => {
    vi.useFakeTimers();
    const daemon = new FakeDaemon({ repos: [{ repo_root: REPO, name: "proj" }], sessions: [session], workspaces: [root] });
    const client = daemon.client();
    const store = createAppStore();
    const sync = startSync({ client, store, connect: daemon.connect, backoff: () => 1000 });
    const advance = (ms: number) => act(async () => { await vi.advanceTimersByTimeAsync(ms); });
    let inertBlurs: { mockRestore(): void } | null = null;
    try {
      renderApp(<App store={store} client={client} refresh={sync.refresh} initialRoute={{ screen: "session", root: "sup1", repo: REPO }} />);
      await advance(1000);
      const terminal = screen.getByTestId("terminal");
      expect(terminal.textContent).toBe("sup1");
      // Keys the pane would hear; and the focus in the app, where the overlay must take it from.
      const typed = vi.fn();
      terminal.addEventListener("keydown", typed);
      const focused = within(nav()).getByTestId("inbox-link");
      focused.focus();
      // Inert as a browser has it (jsdom doesn't): the moment the app goes inert, the focus leaves it for
      // the body, before any effect runs, and nothing inert takes the focus back (React's own restore
      // after its commit included). Where it was must be known from before that.
      const setAttribute = Element.prototype.setAttribute;
      const focus = HTMLElement.prototype.focus;
      const inert = [
        vi.spyOn(Element.prototype, "setAttribute").mockImplementation(function (this: Element, name: string, value: string) {
          setAttribute.call(this, name, value);
          if (name === "inert" && this.contains(document.activeElement)) (document.activeElement as HTMLElement).blur();
        }),
        vi.spyOn(HTMLElement.prototype, "focus").mockImplementation(function (this: HTMLElement, options?: FocusOptions) {
          if (!this.closest("[inert]")) focus.call(this, options);
        }),
      ];
      inertBlurs = { mockRestore: () => inert.forEach((s) => s.mockRestore()) };

      daemon.die();
      await advance(0);
      // A moment's drop shows nothing at all: no overlay yet, and no raw strip.
      expect(screen.queryByTestId("reconnecting")).toBeNull();
      expect(screen.queryByTestId("engine-health")).toBeNull();
      await advance(1000);
      const overlay = screen.getByTestId("reconnecting");
      expect(within(overlay).getByRole("alertdialog")).toBeTruthy();
      expect(within(overlay).queryByRole("button")).toBeNull();
      // Over the last good screen, which stays mounted; nothing raw beside it.
      expect(screen.getByRole("region", { name: "Session" })).toBeTruthy();
      expect(screen.queryByTestId("engine-banner")).toBeNull();
      expect(screen.queryByRole("alert")).toBeNull();
      // Modal: the focus is in it, and the app under it hears no keys: not the pane, not ⌘N, not ⌃`.
      expect(overlay.contains(document.activeElement)).toBe(true);
      fireEvent.keyDown(terminal, { key: "a" });
      fireEvent.keyDown(focused, { key: "n", metaKey: true });
      fireEvent.keyDown(document.activeElement!, { key: "n", metaKey: true });
      fireEvent.keyDown(document.activeElement!, { key: "`", ctrlKey: true });
      await advance(0);
      expect(typed).not.toHaveBeenCalled();
      expect(screen.getByRole("region", { name: "Session" })).toBeTruthy();
      expect(screen.queryByRole("form", { name: "Start a session" })).toBeNull();
      expect(screen.queryByTestId("terminal-panel")).toBeNull();

      // A long wait: a next step, focused, and it asks the engine at once.
      await advance(30000);
      expect(overlay.dataset.phase).toBe("long");
      const again = within(overlay).getByRole("button");
      expect(document.activeElement).toBe(again);
      const asked = daemon.requests.filter((r) => r.path === "/meta").length;
      fireEvent.click(again);
      await advance(0);
      expect(daemon.requests.filter((r) => r.path === "/meta").length).toBeGreaterThan(asked);

      // Back as a new process that finished recovery before reconnect: the gate's fresh
      // rows release the pane even while sync's inbox remains pending.
      let resolveInbox!: (items: []) => void;
      vi.spyOn(client, "inbox").mockReturnValueOnce(new Promise((ok) => { resolveInbox = ok; }));
      daemon.revive();
      await advance(1000);
      expect(screen.queryByTestId("reconnecting")).toBeNull();
      expect(screen.queryByTestId("engine-banner")).toBeNull();
      // The focus goes back where it was.
      expect(document.activeElement).toBe(focused);
      expect(screen.getByTestId("terminal").textContent).toBe("sup1");
      resolveInbox([]);
      await advance(1000);
      expect(paneWaits()).toBe(false);
      expect(screen.getByTestId("terminal").textContent).toBe("sup1");
    } finally { inertBlurs?.mockRestore(); sync.stop(); vi.useRealTimers(); }
  });

  it("first launch with a signed-in CLI offers the permission presets", async () => {
    for (const action of ["skip", "continue", "read-failed"]) {
      localStorage.clear();
      const daemon = new FakeDaemon({ repos: [{ repo_root: REPO, name: "proj" }] });
      daemon.data.policy.preset = "secure";
      const original = structuredClone(daemon.data.policy);
      const store = createAppStore();
      const client = daemon.client();
      if (action === "read-failed") vi.spyOn(client, "permissions").mockRejectedValue(new Error("unavailable"));
      const sync = startSync({ client, store, connect: daemon.connect });
      renderApp(<App store={store} client={client} refresh={sync.refresh} />);
      if (action !== "read-failed") {
        await screen.findByRole("radiogroup", { name: "Permission preset" });
        expect(screen.getByTestId("onb-preset-secure").getAttribute("aria-checked")).toBe("true");
        expect(screen.queryByRole("complementary", { name: "Sidebar" })).toBeNull();
        fireEvent.click(screen.getByTestId("onb-preset-standard"));
        fireEvent.click(screen.getByRole("button", { name: action === "skip" ? "Skip for now" : "Continue with Standard" }));
      }
      expect(await screen.findByRole("form", { name: "Start a session" })).toBeTruthy();
      if (action === "continue") expect(daemon.data.policy.preset).toBe("standard");
      else {
        expect(daemon.data.policy).toEqual(original);
      }
      expect(localStorage.getItem(ONBOARDED_KEY)).toBe("1");
      sync.stop();
      cleanup();
    }
  });

  it("checks the engine on start even when its event stream never opens, and shows a dropped stream", async () => {
    const daemon = new FakeDaemon();
    const store = createAppStore();
    const client = daemon.client();
    // No stream at all: the store stays "connecting"; the check must not wait for it.
    const stuck: WebSocketFactory = () => ({ send() {}, close() {}, onopen: null, onmessage: null, onclose: null, onerror: null });
    daemon.token = "rotated";
    const sync = startSync({ client, store, connect: stuck });
    renderApp(<App store={store} client={client} refresh={sync.refresh} />);
    // The sign-in gate asks the engine first, without the stream either: it says what's wrong, with Retry,
    // rather than opening an app it can't know is signed in.
    await waitFor(() => expect(screen.getByTestId("signin-gate-failed").textContent).toContain("missing or wrong token"));
    // Back with the right token: the app, whose check didn't wait on the stream either.
    daemon.token = TOKEN;
    fireEvent.click(within(screen.getByTestId("signin-gate-failed")).getByRole("button", { name: "Retry" }));
    await screen.findByRole("complementary", { name: "Sidebar" });
    expect(store.getState().connection).not.toBe("open");
    expect(screen.queryByTestId("engine-banner")).toBeNull();
    sync.stop();
    cleanup();

    // The engine answered, then its event stream drops for a moment: nothing flashes up, raw or overlaid.
    vi.useFakeTimers();
    const live = new FakeDaemon();
    const store2 = createAppStore();
    const sync2 = startSync({ client: live.client(), store: store2, connect: live.connect, backoff: () => 5 });
    try {
      renderApp(<App store={store2} client={live.client()} refresh={sync2.refresh} />);
      await act(async () => { await vi.advanceTimersByTimeAsync(0); });
      expect(store2.getState().connection).toBe("open");
      expect(screen.getByRole("complementary", { name: "Sidebar" })).toBeTruthy();
      expect(screen.queryByTestId("engine-banner")).toBeNull();
      // Observe the closed state before allowing the scheduled reconnect to run.
      await act(async () => {
        live.drop();
        await vi.advanceTimersByTimeAsync(0);
      });
      expect(store2.getState().connection).toBe("closed");
      expect(screen.queryByTestId("engine-banner")).toBeNull();
      expect(screen.queryByTestId("reconnecting")).toBeNull();
      await act(async () => { await vi.advanceTimersByTimeAsync(5); });
      expect(store2.getState().connection).toBe("open");
      expect(screen.queryByTestId("engine-banner")).toBeNull();
    } finally {
      sync2.stop();
      cleanup();
      vi.useRealTimers();
    }
  });
});

describe("closing a session", () => {
  beforeEach(() => localStorage.setItem(ONBOARDED_KEY, "1"));
  /* A second live session in the same repo, on its own worktree. */
  const other: SessionDTO = { ...session, id: "sup2", workspace_id: "proj/other", goal: "Fix the cache" };
  const otherWs = { ...root, id: "proj/other", name: "other", branch: "other", path: `${REPO}/.brindle/worktrees/other`, agents: [{ ...root.agents![0], id: "sup2", window: windowOf("sup2") }] };
  const done: GoalDTO = { ...goal, state: "done", goal_phase: "done" };
  const closePosts = (daemon: FakeDaemon) => daemon.requests.filter((r) => r.method === "POST" && r.path.startsWith("/sessions/") && r.path.endsWith("/close")).map((r) => r.path);
  const sessionRow = (id: string) => within(nav()).queryByTestId(`tree-session-${id}`);

  it("Done → Close session: one click, the session leaves the sidebar at once and the view moves to the next session", async () => {
    const daemon = new FakeDaemon({ repos: [{ repo_root: REPO, name: "proj" }], sessions: [session, other], workspaces: [root, worker, otherWs], goal: done });
    const { client, store, sync } = connectDaemon(daemon);
    renderApp(<App store={store} client={client} refresh={sync.refresh} initialRoute={{ screen: "session", root: "sup1", repo: REPO, agent: "sup1" }} />);
    await waitFor(() => expect(screen.getByTestId("terminal").textContent).toBe("sup1"));
    // Finished: progress is complete and Close session sits under the milestone list.
    const close = await within(nav()).findByRole("button", { name: "Close session" });
    const context = within(nav()).getByTestId("session-context");
    expect(within(context).getByRole("progressbar").getAttribute("aria-valuenow")).toBe("100");
    expect(within(context).queryByTestId("goal-phase")).toBeNull();
    expect(within(context).getByRole("list", { name: "Milestones" }).compareDocumentPosition(close) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
    expect(sessionRow("sup1")).toBeTruthy();

    fireEvent.click(close);
    // At once, before the engine answers: no confirmation, no "Closing…", the row gone, the next session on screen.
    expect(screen.queryByRole("dialog")).toBeNull();
    expect(screen.queryByText(/Closing/)).toBeNull();
    expect(sessionRow("sup1")).toBeNull();
    expect(sessionRow("sup2")).toBeTruthy();
    await waitFor(() => expect(screen.getByTestId("terminal").textContent).toBe("sup2"));
    await waitFor(() => expect(closePosts(daemon)).toEqual(["/sessions/sup1/close"]));
    // The engine closed the whole session (its worker too) and keeps it out of the list; branches stay.
    expect(daemon.data.closed.map((a) => a.id)).toEqual(["sup1", "w1"]);
    expect(daemon.data.workspaces.map((w) => w.id)).toEqual(["proj", "proj/feat-ls", "proj/other"]);
    await waitFor(() => expect(daemon.requests.filter((r) => r.path === "/sessions").length).toBeGreaterThan(2));
    expect(sessionRow("sup1")).toBeNull();
    expect(within(nav()).queryByTestId("close-error")).toBeNull();
  });

  it.each([
    ["its own workspace kept, with work in it", [] as string[], "Close session · 1 unmerged branch"],
    ["a worker under it still running there", ["w9"], "Close session · 1 worker running · 1 unmerged branch"],
  ])("a paused session with no snapshot root still says what its close stops: %s", async (_, running, label) => {
    const cache: SessionDTO = { ...paused, workspace_id: "proj/cache" };
    const cacheWs = {
      ...worker,
      id: "proj/cache",
      name: "cache",
      branch: "cache",
      path: `${REPO}/.brindle/worktrees/cache`,
      ahead: 3,
      dirty: 1,
      agents: running.map((id) => ({ ...worker.agents![0], id, parent_id: "sup0" })),
    };
    const daemon = new FakeDaemon({ repos: [{ repo_root: REPO, name: "proj" }], sessions: [session, cache], workspaces: [root, worker, cacheWs], goal });
    const { client, store, sync } = connectDaemon(daemon);
    renderApp(<App store={store} client={client} refresh={sync.refresh} initialRoute={{ screen: "session", root: "sup0", repo: REPO, agent: "sup0" }} />);
    await waitFor(() => expect(nav().querySelector('[data-tree-session="sup0"]')).toBeTruthy());
    await waitFor(() => expect(store.getState().synced).toBe(true));
    fireEvent.click(within(screen.getByTestId("session-bar")).getByRole("button", { name: "More actions" }));
    expect(within(screen.getByRole("menu")).getByTestId("close-session").textContent).toBe(label);
  });

  it("a close the engine refuses brings the session back to the sidebar and says why", async () => {
    const daemon = new FakeDaemon({ repos: [{ repo_root: REPO, name: "proj" }], sessions: [session, other], workspaces: [root, worker, otherWs], goal: done });
    const client = new DaemonClient({
      baseUrl: BASE_URL,
      token: TOKEN,
      fetch: (input, init) =>
        String(input).endsWith("/v1/sessions/sup1/close")
          ? Promise.resolve(new Response(JSON.stringify({ error: { code: "conflict", message: "the engine is busy" } }), { status: 409, headers: { "Content-Type": "application/json" } }))
          : daemon.fetch(input, init),
    });
    const { store, sync } = connectDaemon(daemon, client);
    renderApp(<App store={store} client={client} refresh={sync.refresh} initialRoute={{ screen: "session", root: "sup1", repo: REPO, agent: "sup1" }} />);
    // The app shows once its first-launch gate has asked the engine.
    fireEvent.click(await within(await screen.findByRole("complementary", { name: "Sidebar" })).findByRole("button", { name: "Close session" }));
    expect(sessionRow("sup1")).toBeNull();
    await waitFor(() => expect(within(nav()).getByTestId("close-error").textContent).toContain("Couldn't close sup1"));
    expect(sessionRow("sup1")).toBeTruthy();
    expect(screen.queryByRole("dialog")).toBeNull();
  });
});

/* The sign-in gate: the app needs a brindle account, before onboarding and before the app. */
describe("the sign-in gate", () => {
  const SIGNED_OUT = { signed_in: false };
  const start = (daemon: FakeDaemon, fetch?: typeof globalThis.fetch) => {
    const store = createAppStore();
    const client = fetch ? new DaemonClient({ baseUrl: BASE_URL, token: TOKEN, fetch }) : daemon.client();
    const sync = startSync({ client, store, connect: daemon.connect });
    const openUrl = vi.fn(() => Promise.resolve());
    renderApp(<App store={store} client={client} refresh={sync.refresh} openUrl={openUrl} />);
    return { sync, openUrl };
  };
  const gate = () => screen.findByTestId("signin-gate");
  const sidebar = () => screen.queryByRole("complementary", { name: "Sidebar" });
  const providersAsked = (daemon: FakeDaemon) => daemon.requests.filter((r) => r.path === "/providers/installed").length;
  /* Nothing but brindle's sign-in: no sidebar, no onboarding step, no way past it. */
  const onlySignIn = () => {
    expect(screen.getByTestId("onboarding").getAttribute("data-step")).toBe("signin");
    expect(screen.getByRole("heading", { level: 1 }).textContent).toBe("Sign in to brindle");
    expect(sidebar()).toBeNull();
    expect(screen.queryByRole("form", { name: "Start a session" })).toBeNull();
    expect(screen.queryByRole("button", { name: "Skip for now" })).toBeNull();
    expect(screen.getByTestId("signin-free").textContent).toContain("Free account");
  };

  it("signed out: only the sign-in screen, and the providers aren't asked about until it's done", async () => {
    const daemon = new FakeDaemon({ account: SIGNED_OUT, providers: freshProviders() });
    start(daemon);
    await gate();
    onlySignIn();
    await flush();
    expect(providersAsked(daemon)).toBe(0);
  });

  it("picks up a sign-in made elsewhere when the signed-out window regains focus", async () => {
    localStorage.setItem(ONBOARDED_KEY, "1");
    const daemon = new FakeDaemon({ account: SIGNED_OUT, repos: [{ repo_root: REPO, name: "proj" }] });
    start(daemon);
    const signIn = await gate();

    fireEvent.focus(window);
    await flush();
    expect(screen.getByTestId("signin-gate")).toBe(signIn);

    daemon.data.account = { signed_in: true, plan: "free" };
    fireEvent.focus(window);

    expect(await screen.findByRole("form", { name: "Start a session" })).toBeTruthy();
    expect(screen.queryByTestId("signin-gate")).toBeNull();
    await flush();
    const accountReads = () => daemon.requests.filter((r) => r.path === "/account").length;
    const before = accountReads();
    fireEvent.focus(window);
    await flush();
    expect(accountReads()).toBe(before);
  });

  it("loads meta and the snapshot while the account read is pending", async () => {
    const daemon = new FakeDaemon({ account: SIGNED_OUT });
    let releaseAccount!: () => void;
    const pending = new Promise<void>((resolve) => { releaseAccount = resolve; });
    let accountStarted = false;
    const { sync } = start(daemon, async (input, init) => {
      if (new URL(String(input)).pathname === "/v1/account") {
        accountStarted = true;
        await pending;
      }
      return daemon.fetch(input, init);
    });
    try {
      await act(async () => {
        // Let the fake event socket open and the initial sync read settle.
        await Promise.resolve();
        await sync.idle();
      });
      expect(accountStarted).toBe(true);
      const paths = daemon.requests.map((request) => request.path);
      expect(paths).toContain("/snapshot");
      expect(paths).toContain("/meta");
      expect(sidebar()).toBeNull();
      expect(providersAsked(daemon)).toBe(0);
    } finally {
      releaseAccount();
    }
    await gate();
  });

  it("app opened from an agent says how to reopen it", async () => {
    vi.useFakeTimers();
    const daemon = new FakeDaemon();
    const requests: string[] = [];
    const client = new DaemonClient({ baseUrl: BASE_URL, token: TOKEN, fetch: async (input) => {
      requests.push(String(input));
      return new Response(JSON.stringify({ error: { code: "agent_caller", message: "refused: the caller runs under brindle agent w1" } }), { status: 403, headers: { "Content-Type": "application/json" } });
    } });
    const { store, sync } = connectDaemon(daemon, client);
    renderApp(<App store={store} client={client} refresh={sync.refresh} onAgentRefused={sync.stop} />);
    await act(async () => { await vi.advanceTimersByTimeAsync(100); });
    expect(screen.getByRole("alert").textContent).toContain("brindle was opened from an agent's terminal. Open it from the Dock");
    expect(screen.queryByTestId("signin-gate")).toBeNull();
    expect(sidebar()).toBeNull();
    expect(screen.queryByRole("button")).toBeNull();
    expect(store.getState().connection).toBe("closed");
    const count = requests.length;
    daemon.drop();
    await act(async () => { await vi.advanceTimersByTimeAsync(60000); });
    expect(requests).toHaveLength(count);
    expect(requests.some((path) => path.endsWith("/providers/installed"))).toBe(false);
  });

  it("onboarded on this Mac with a CLI signed in, but signed out of brindle: still the gate, then the app once signed in", async () => {
    localStorage.setItem(ONBOARDED_KEY, "1");
    const daemon = new FakeDaemon({ account: SIGNED_OUT, repos: [{ repo_root: REPO, name: "proj" }], providers: freshProviders({ claude: { path: "/home/u/.local/bin/claude", version: "2.1.47", signed_in: true }, opencode: { path: "/usr/local/bin/opencode", version: "0.9.0" } }) });
    daemon.deferLogin = true;
    const { openUrl } = start(daemon);
    await gate();
    onlySignIn();
    // Not the first launch: no step count.
    expect(screen.queryByText(/^Step \d+ of \d+/)).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "Sign in with your browser" }));
    await waitFor(() => expect(openUrl).toHaveBeenCalledWith(daemon.data.loginUrl));
    onlySignIn();
    daemon.completeLogin();
    expect(await screen.findByRole("form", { name: "Start a session" })).toBeTruthy();
    expect(sidebar()).toBeTruthy();
    expect(screen.queryByTestId("signin-gate")).toBeNull();
  });

  it("signed in: straight to the app when onboarded, to onboarding when not", async () => {
    localStorage.setItem(ONBOARDED_KEY, "1");
    const daemon = new FakeDaemon({ repos: [{ repo_root: REPO, name: "proj" }] });
    const first = start(daemon);
    expect(await screen.findByRole("form", { name: "Start a session" })).toBeTruthy();
    expect(screen.queryByTestId("signin-gate")).toBeNull();
    first.sync.stop();
    cleanup();

    localStorage.clear();
    const fresh = new FakeDaemon({ providers: freshProviders() });
    const second = start(fresh);
    await waitFor(() => expect(screen.getByTestId("onboarding").getAttribute("data-step")).toBe("connect"), { timeout: 3000 });
    expect(screen.queryByTestId("signin-gate")).toBeNull();
    expect(sidebar()).toBeNull();
    second.sync.stop();
  });

  it("recovers from a failed account read without sending a daily ping on open", async () => {
    localStorage.setItem(ONBOARDED_KEY, "1");
    const daemon = new FakeDaemon({ repos: [{ repo_root: REPO, name: "proj" }] });
    let failing = true;
    let pings = 0;
    let privacy = 0;
    start(daemon, async (input, init) => {
      const { pathname } = new URL(String(input));
      if (pathname === "/v1/account" && failing) return new Response(null, { status: 503 });
      if (pathname === "/v1/active-ping") {
        return Response.json({ notice_seen: true, enabled: true, policy_url: "https://example.com/privacy", policy_version: "v2" });
      }
      if (pathname === "/v1/active-ping/send" && init?.method === "POST") {
        if (JSON.parse(String(init.body)).privacy_only === true) privacy++;
        else pings++;
        return new Response(null, { status: 204 });
      }
      return daemon.fetch(input, init);
    });
    const failed = await screen.findByTestId("signin-gate-failed");
    expect(failed.textContent).toContain("Couldn't check your brindle account");
    onlySignIn();
    await flush();
    expect(sidebar()).toBeNull();
    expect(pings).toBe(0);
    expect(privacy).toBe(1);
    failing = false;
    fireEvent.click(within(failed).getByRole("button", { name: "Retry" }));
    expect(await screen.findByRole("form", { name: "Start a session" })).toBeTruthy();
    expect(screen.queryByTestId("signin-gate")).toBeNull();
    await flush();
    expect(pings).toBe(0);
    expect(privacy).toBe(1);
    expect(screen.queryByRole("link", { name: "Read it" })).toBeNull();
  });

  it("a first launch: sign in, then New session with its demo offer, as before", async () => {
    // The CLI used before this app: a repo registered already, Claude Code signed in; brindle not yet.
    const daemon = new FakeDaemon({ account: SIGNED_OUT, repos: [{ repo_root: REPO, name: "proj" }] });
    const steps: string[] = [];
    start(daemon, (input, init) => {
      if (new URL(String(input)).pathname === "/v1/active-ping/funnel" && init?.method === "POST") {
        steps.push(JSON.parse(String(init.body)).step);
        return Promise.resolve(Response.json({ recorded: true }));
      }
      return daemon.fetch(input, init);
    });
    await gate();
    expect(steps).toEqual(["opened", "sign_in_shown"]);
    expect(screen.queryByText(/^Step \d+ of \d+/)).toBeNull();
    expect(screen.queryByRole("region", { name: "Practice run" })).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "Sign in with your browser" }));
    expect(await screen.findByRole("radiogroup", { name: "Permission preset" })).toBeTruthy();
    fireEvent.click(screen.getByRole("button", { name: "Skip for now" }));
    expect(await screen.findByRole("form", { name: "Start a session" })).toBeTruthy();
    expect(screen.getByRole("region", { name: "Practice run" })).toBeTruthy();
    expect(localStorage.getItem(ONBOARDED_KEY)).toBe("1");
    expect(daemon.demos).toEqual([]);
    expect(steps).toEqual(["opened", "sign_in_shown", "signed_in"]);
  });
});
