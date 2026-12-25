import { act, cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { StrictMode, createElement, type ReactNode } from "react";
import { afterEach, expect, it, vi } from "vitest";
import App from "../App";
import { DaemonError, type DaemonClient, type SharedDesign } from "../api/client";
import { DaemonContext } from "../api/context";
import { ONBOARDED_KEY } from "../api/providers";
import type { Route } from "../routes";
import type { ShareLinkDesignClient } from "../screens/Session/Visuals/client";
import { LibraryDesign } from "../screens/Session/Visuals/LibraryDesign";
import { SharedLinkReader } from "../screens/Session/Visuals/SharedLinkReader";
import { initialChat, type ChatState } from "../store/chat";
import { createAppStore } from "../store/store";
import { StoreContext } from "../store/useStore";
import { FakeDaemon } from "../test/fakeDaemon";
import { connectDaemon, renderApp } from "../test/harness";
import { DeepLinkInbox, deepLinkRoute, parseDeepLink, useDeepLinks, type DeepLinkSource } from "./deeplink";

afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
});

const TOKEN = "dsl_" + "Ab3_-".repeat(8) + "xyz";

const plan: SharedDesign = {
  id: "link_0123456789abcdef", session: "", title: "Cloud workers", rev: 3, state: "open", markdown: "Why.", lede: "Why.",
  sections: [{ id: "s", title: "Summary", markdown: "Workers run here." }], decisions: [], split: [], queued: 0, created_at: 0,
  me: "u_me", author: null, can_comment: false, can_suggest: false, can_sign_off: false, signed_off: false, gate: null,
};

it.each([
  [`brindle://plan/b/${TOKEN}`, { org: null, team: null, plan: null }],
  [`brindle://plan/acme/checkout-latency/${TOKEN}`, { org: "acme", team: null, plan: "checkout-latency" }],
  [`brindle://plan/acme/payments/checkout-latency/${TOKEN}`, { org: "acme", team: "payments", plan: "checkout-latency" }],
  [`brindle://plan/b/${TOKEN}/`, { org: null, team: null, plan: null }],
])("reads the plan a link names: %s", (raw, slugs) => {
  expect(parseDeepLink(raw)).toEqual({ kind: "plan", token: TOKEN, ...slugs });
});

it.each([
  ["another scheme", `https://plans.pawdelta.com/b/${TOKEN}`],
  ["another kind of brindle link", "brindle://visual/v_1"],
  ["a token cut short", `brindle://plan/b/${TOKEN.slice(0, -1)}`],
  ["a token that isn't one", `brindle://plan/b/abc_${"x".repeat(43)}`],
  ["two segments without b", `brindle://plan/acme/${TOKEN}`],
  ["too many segments", `brindle://plan/a/b/c/d/${TOKEN}`],
  ["a query", `brindle://plan/b/${TOKEN}?next=1`],
  ["a path that climbs", `brindle://plan/../b/${TOKEN}`],
  ["an empty segment", `brindle://plan//x/${TOKEN}`],
  ["not a string", 42],
])("refuses %s", (_why, raw) => {
  expect(parseDeepLink(raw)).toBeNull();
});

it("an org link opens Settings › Account on that org, and the same link followed again acts again", () => {
  const first = deepLinkRoute("brindle://org/org_team-1/", null);
  const again = deepLinkRoute("brindle://org/org_team-1", null);
  expect(first).toMatchObject({ screen: "account", org: "org_team-1" });
  expect(again).toMatchObject({ screen: "account", org: "org_team-1" });
  expect(again.screen === "account" && first.screen === "account" && again.ask !== first.ask).toBe(true);
});

it.each([
  ["no id", "brindle://org/"],
  ["a second segment", "brindle://org/acme/x"],
  ["a query", "brindle://org/acme?switch=1"],
  ["an escaped character", "brindle://org/ac%2Fme"],
  ["a path that climbs", "brindle://org/../acme"],
  ["an escaped document id", "brindle://doc/doc%2Fother"],
  ["an escaped org id on a document link", "brindle://doc/doc_1?org=org%2Facme"],
  ["two org parameters on a document link", "brindle://doc/doc_1?org=acme&org=other"],
  ["a line break in a document id", "brindle://doc/doc_1\n"],
  ["an escaped session on an inbox link", "brindle://inbox?session=sup%2F1"],
])("a link with %s opens the invalid-link page", (_why, raw) => {
  expect(deepLinkRoute(raw, null)).toEqual({ screen: "plan-link", link: null, from: undefined });
});

it.each([
  ["brindle://inbox", { screen: "inbox" }],
  ["brindle://inbox?session=sup1", { screen: "inbox", session: "sup1" }],
])("an inbox link (a Windows notification's click) opens the Inbox: %s", (raw, route) => {
  expect(deepLinkRoute(raw, null)).toEqual(route);
});

it("a document link without an org opens the document directly", () => {
  expect(deepLinkRoute("brindle://doc/doc_1", null)).toMatchObject({
    screen: "doc-link", link: { doc: "doc_1", org: null },
  });
});

/* The shell's queue, as api/tauri.ts reads it: links waiting, and a nudge for the next ones once
   it listens (`listening`: when that registration finishes; at once by default). */
function shell(waiting: string[], listening: Promise<void> = Promise.resolve()) {
  let nudge = () => {};
  const source: DeepLinkSource = {
    take: async () => waiting.splice(0),
    subscribe: (on) => listening.then(() => { nudge = on; }),
  };
  return { inbox: new DeepLinkInbox(source), waiting, arrive: (raw: string) => act(async () => { waiting.push(raw); nudge(); }) };
}

const SIGNED_IN: ChatState = { ...initialChat, on: true, org: "o_acme", me: { sub: "u_me" }, convs: { c_general: { conv: "c_general" } } };

function Opener({ inbox, onRoute }: { inbox: DeepLinkInbox; onRoute(r: Route): void }) {
  useDeepLinks(inbox, onRoute, () => ({ screen: "inbox" }), () => SIGNED_IN);
  return null;
}

it.each<[string, string, Route[]]>([
  ["the message it names", "brindle://chat/o_acme/c_general?seq=4", [{ screen: "chat", conv: "c_general", at: 4 }]],
  ["a reply in its thread", "brindle://chat/o_acme/c_general?seq=2&root=7", [{ screen: "chat", conv: "c_general", thread: 7, at: 2 }]],
  ["nothing: malformed", "brindle://chat/o_acme/c_general?seq=4&next=x", []],
  ["nothing: a path that climbs", "brindle://chat/o_acme/../v1", []],
  ["nothing: another account", "brindle://chat/o_other/c_general?seq=4", []],
  ["the Inbox: a conversation not held", "brindle://chat/o_acme/c_gone?seq=4", [{ screen: "inbox" }]],
  ["the Inbox: a name every object has", "brindle://chat/o_acme/constructor", [{ screen: "inbox" }]],
])("a chat link pushed by a notification's click opens %s", async (_what, raw, expected) => {
  const routes: Route[] = [];
  const { inbox } = shell([]);
  await act(async () => { render(createElement(Opener, { inbox, onRoute: (r: Route) => routes.push(r) })); });
  act(() => inbox.push(raw));
  expect(routes).toEqual(expected);
});

it.each<[string, ChatState, Route[]]>([
  ["opens once the account is verified, the newest only", SIGNED_IN, [{ screen: "chat", conv: "c_general", at: 4 }]],
  ["is dropped when chat turns out to be off", { ...initialChat, whyOff: "disabled" }, []],
])("a chat link that came while chat was still connecting %s", async (_what, next, expected) => {
  const routes: Route[] = [];
  const { inbox } = shell([]);
  let chat: ChatState = { ...initialChat, on: true, org: "o_acme", link: "connecting" };
  let changed = () => {};
  const become = (state: ChatState) => act(() => { chat = state; changed(); });
  function Waiting() {
    useDeepLinks(inbox, (r) => routes.push(r), () => null, () => chat, (cb) => { changed = cb; return () => {}; });
    return null;
  }
  await act(async () => { render(createElement(Waiting)); });
  act(() => { inbox.push("brindle://chat/o_acme/c_general?seq=3"); inbox.push("brindle://chat/o_acme/c_general?seq=4"); });
  expect(routes).toEqual([]);
  become(next);
  become(SIGNED_IN);
  expect(routes).toEqual(expected);
});

it("a chat link still waiting is dropped once the person goes somewhere else", async () => {
  const connecting = { on: true, link: "connecting" as const, org: "o_acme" };
  const daemon = new FakeDaemon({ chat: { state: connecting, messages: {}, threads: {}, pending: [], members: {}, people: [] } });
  const { client, store, sync } = connectDaemon(daemon);
  let arrived = () => {};
  const queued: string[] = [];
  const inbox = new DeepLinkInbox({ take: async () => queued.splice(0), subscribe: async (notify) => { arrived = notify; } });
  localStorage.setItem(ONBOARDED_KEY, "1");
  try {
    renderApp(createElement(App, { client, store, refresh: sync.refresh, deepLinks: inbox, initialRoute: { screen: "inbox" }, openUrl: vi.fn(async () => {}) }));
    await screen.findByRole("region", { name: "Inbox" }, { timeout: 4000 });
    await act(async () => { queued.push("brindle://chat/o_acme/c_general"); arrived(); });
    await act(async () => fireEvent.click(screen.getByRole("button", { name: /New session/ })));
    await act(async () => store.dispatch({ type: "chat_state", state: { ...connecting, link: "live", me: { sub: "u_me", handle: "me" },
      conversations: [{ conv: "c_general", type: "channel", name: "general", visibility: "open", state: "active", head: 0, read_seq: 0, version: 1, links: [] }] } }));
    expect(screen.queryByTestId("channel-view")).toBeNull();
  } finally {
    localStorage.removeItem(ONBOARDED_KEY);
  }
});

it("a link waiting at start opens once, though React runs the effect twice", async () => {
  const routes: Route[] = [];
  const { inbox, waiting } = shell([`brindle://plan/b/${TOKEN}`]);
  await act(async () => { render(createElement(StrictMode, null, createElement(Opener, { inbox, onRoute: (r: Route) => routes.push(r) }))); });
  expect(routes.map((r) => r.screen === "plan-link" && r.link?.token)).toEqual([TOKEN]);
  expect(waiting).toEqual([]);
});

it("a link that comes while the app starts listening still opens", async () => {
  let ready!: () => void;
  const routes: Route[] = [];
  const { inbox, waiting } = shell([], new Promise<void>((resolve) => { ready = resolve; }));
  await act(async () => { render(createElement(Opener, { inbox, onRoute: (r: Route) => routes.push(r) })); });
  // Queued by the shell before anything listened: no nudge reaches the page.
  waiting.push(`brindle://plan/b/${TOKEN}`);
  await act(async () => ready());
  expect(routes).toHaveLength(1);
});

function withApp(children: ReactNode, client: Partial<DaemonClient> = {}) {
  const store = createAppStore();
  const tree = createElement(StoreContext.Provider, { value: store },
    createElement(DaemonContext.Provider, { value: client as DaemonClient }, children));
  return { store, tree };
}

it("signs in, offers the named org, and opens the Library reader after an explicit switch", async () => {
  const doc = "doc_1";
  const orgs = (current: string) => [
    { id: "org_sam", name: "Sam", plan: "pro", role: "owner", personal: true, current: current === "org_sam" },
    { id: "org_acme", name: "Acme", plan: "team", role: "member", personal: false, current: current === "org_acme" },
    { id: "org_other", name: "Other", plan: "team", role: "member", personal: false, current: false },
  ];
  const personal = { signed_in: true, plan: "pro", org_id: "org_sam", orgs: orgs("org_sam") };
  const team = { ...personal, plan: "team", org_id: "org_acme", orgs: orgs("org_acme") };
  const daemon = new FakeDaemon({
    account: { signed_in: false },
    accountAfterLogin: personal,
    orgs: { org_acme: { account: team, costEntitled: false } },
  });
  daemon.seedLive(doc, { lede: plan.lede }, { plan: { ...plan, id: doc }, me: "u_me", author: "u_author" });
  daemon.deferLogin = true;
  const { client, store, sync } = connectDaemon(daemon);
  const { inbox, waiting } = shell([`brindle://doc/${doc}?org=org_acme`]);
  const openUrl = vi.fn(async () => {});
  localStorage.setItem(ONBOARDED_KEY, "1");
  try {
    renderApp(createElement(App, { client, store, refresh: sync.refresh, deepLinks: inbox, openUrl }));
    // A whole app beside every other test file can take longer than the default wait.
    const slow = { timeout: 4000 };
    await screen.findByTestId("signin-gate", {}, slow);
    expect(waiting).toHaveLength(1);
    await act(async () => fireEvent.click(screen.getByRole("button", { name: "Sign in with your browser" })));
    // The daemon sends the sign-in URL on a later task, which `act` doesn't wait for: finishing before it
    // would finish no sign-in.
    await waitFor(() => expect(openUrl).toHaveBeenCalled(), slow);
    await act(async () => daemon.completeLogin());

    const prompt = await screen.findByTestId("org-switch-prompt", {}, slow);
    expect(daemon.orgSwitches).toEqual([]);
    expect(daemon.orgLinkAsks).toEqual([]);
    expect(daemon.requests.some(({ path }) => path === `/library/designs/${doc}/plan`)).toBe(false);
    fireEvent.click(within(prompt).getByRole("button"));
    expect(await screen.findByText("Workers run here.", {}, slow)).toBeTruthy();
    expect(screen.getByTestId("shared-design-reader")).toBeTruthy();
    expect(daemon.orgSwitches).toEqual(["org_acme"]);
  } finally {
    localStorage.removeItem(ONBOARDED_KEY);
  }
});

it("rejects an invalid link without side effects: the calm page, and nothing read, fetched or opened", async () => {
  const fetching = vi.spyOn(globalThis, "fetch");
  const opening = vi.spyOn(window, "open").mockReturnValue(null);
  const routes: Route[] = [];
  const { inbox, arrive } = shell([]);
  await act(async () => { render(createElement(Opener, { inbox, onRoute: (r: Route) => routes.push(r) })); });
  await arrive("brindle://plan/../../v1/agents?kill=1");
  expect(routes).toEqual([{ screen: "plan-link", link: null, from: { screen: "inbox" } }]);

  const client: ShareLinkDesignClient = { shareLinkDesign: vi.fn(async () => plan) };
  const route = routes[0] as Extract<Route, { screen: "plan-link" }>;
  await act(async () => { render(createElement(SharedLinkReader, { client, link: route.link, onBack: () => {} })); });
  expect(screen.getByTestId("deep-link-invalid")).toBeTruthy();
  expect(client.shareLinkDesign).not.toHaveBeenCalled();
  expect(fetching).not.toHaveBeenCalled();
  expect(opening).not.toHaveBeenCalled();
});

it("opens a plan link through the link, read only, and Back goes to where the person was", async () => {
  const routes: Route[] = [];
  const { inbox } = shell([`brindle://plan/acme/cloud-workers/${TOKEN}`]);
  await act(async () => { render(createElement(Opener, { inbox, onRoute: (r: Route) => routes.push(r) })); });
  const route = routes[0] as Extract<Route, { screen: "plan-link" }>;
  expect(route.link?.token).toBe(TOKEN);
  // From one link's page to the next, Back still goes to where the person was before either.
  expect(deepLinkRoute(`brindle://plan/b/${TOKEN}`, route)).toMatchObject({ from: { screen: "inbox" } });
  cleanup();

  const read = vi.fn(async (_token: string) => plan);
  const back = vi.fn();
  await act(async () => { render(createElement(SharedLinkReader, { client: { shareLinkDesign: read }, link: route.link, onBack: back })); });
  expect(screen.getByText("Workers run here.")).toBeTruthy();
  expect(read.mock.calls.every(([token]) => token === TOKEN)).toBe(true);
  expect(screen.queryByRole("button", { name: "Comment" })).toBeNull();
  fireEvent.click(screen.getByRole("button", { name: /Back/ }));
  expect(back).toHaveBeenCalled();
});

it("a link to a design shared with this account opens it as the Library does, with its rights; a refused one opens nothing", async () => {
  // The daemon answers with the Library's own doc id only for someone the design is shared with.
  const design: SharedDesign = {
    ...plan, id: "doc_1", author: "u_author", can_edit: true, can_comment: true, can_suggest: true, can_sign_off: true,
    gate: { state: "waiting", required: 1, signed: 0, waiting_on: ["u_me"], reviewers: [{ sub: "u_me", required: true, status: "waiting", you: true }] },
  };
  let read: () => Promise<SharedDesign> = async () => design;
  const sharedDesign = vi.fn(async () => ({ ...design, title: "Design doc" }));
  const client = {
    shareLinkDesign: () => read(),
    libraryDesignPlan: async () => { throw new DaemonError("not_found", "not shared from here", 404); },
    designWorkItems: async () => { throw new DaemonError("not_found", "none", 404); },
    sharedDesign, writeSharedDesign: async () => design, libraryPeople: async () => ({ people: [] }),
    designShareLink: async () => ({ available: true, link: null }), copyDesignShareLink: async () => ({ available: true, link: null }),
    revokeDesignShareLink: async () => ({ available: true, link: null }),
  } as unknown as DaemonClient;
  const open = () => createElement(SharedLinkReader, {
    client, link: parseDeepLink(`brindle://plan/acme/payments/cloud-workers/${TOKEN}`), onBack: () => {},
    member: (d: { id: string; title: string }) => createElement(LibraryDesign, { client, docId: d.id, title: d.title, onBack: () => {} }),
  });
  await act(async () => { render(open()); });
  expect(sharedDesign).toHaveBeenCalledWith("doc_1", undefined);
  expect(screen.getByRole("heading", { level: 1, name: "Cloud workers" })).toBeTruthy();       // the link's name for it
  expect((screen.getByRole("radio", { name: /Suggesting/ }) as HTMLButtonElement).disabled).toBe(false);
  expect(screen.getByRole("button", { name: "Share" })).toBeTruthy();                         // an editor's
  cleanup();

  read = async () => { throw new DaemonError("not_found", "This link doesn't open a plan for this account.", 404); };
  await act(async () => { render(open()); });
  expect(screen.getByTestId("deep-link-failed")).toBeTruthy();
  expect(screen.queryByText("Workers run here.")).toBeNull();
});

it("signed out, or the sign-in lost while the plan is open, asks the person to sign in, then opens the plan", async () => {
  vi.useFakeTimers({ toFake: ["setInterval", "clearInterval"] });
  let signedIn = false;
  const read = vi.fn(async () => {
    if (!signedIn) throw new DaemonError("signed_out", "sign in to brindle to open this link", 402);
    return plan;
  });
  let jobs = 0;
  const { store, tree } = withApp(
    createElement(SharedLinkReader, { client: { shareLinkDesign: read, accountLogin: async () => ({ job: `j${++jobs}`, kind: "account.login" }) },
      link: parseDeepLink(`brindle://plan/b/${TOKEN}`), onBack: () => {} }),
  );
  const signIn = async () => {
    expect(screen.getByTestId("deep-link-sign-in")).toBeTruthy();
    expect(screen.queryByText("Workers run here.")).toBeNull();
    await act(async () => fireEvent.click(screen.getByRole("button", { name: "Sign in" })));
    signedIn = true;
    await act(async () => {
      store.dispatch({ type: "stream", message: { type: "event", id: jobs, ts: 0, kind: "job.done", repo_root: null, root_id: null, agent_id: null, workspace_id: null, task_id: null, payload: { job: `j${jobs}` } } });
    });
    expect(screen.getByText("Workers run here.")).toBeTruthy();
  };
  try {
    await act(async () => { render(tree); });
    await signIn();
    // Open, then a later read finds the sign-in gone: the same sign-in, and the plan again after it.
    signedIn = false;
    await act(async () => { vi.advanceTimersByTime(30_000); });
    await signIn();
  } finally {
    vi.useRealTimers();
  }
});

it("a late 402 from an obsolete read undoes neither a newer read nor a sign-in since", async () => {
  vi.useFakeTimers({ toFake: ["setInterval", "clearInterval"] });
  const calls: { ok(): void; signedOut(): void }[] = [];
  const read = vi.fn(() => new Promise<SharedDesign>((resolve, reject) => {
    calls.push({ ok: () => resolve(plan), signedOut: () => reject(new DaemonError("signed_out", "sign in", 402)) });
  }));
  const { store, tree } = withApp(
    createElement(SharedLinkReader, { client: { shareLinkDesign: read, accountLogin: async () => ({ job: "j1", kind: "account.login" }) },
      link: parseDeepLink(`brindle://plan/b/${TOKEN}`), onBack: () => {} }),
  );
  const poll = () => act(async () => { vi.advanceTimersByTime(30_000); });
  const shown = () => !!screen.queryByText("Workers run here.");
  try {
    await act(async () => { render(tree); });
    await act(async () => calls[0].ok());                   // the first read: the reader opens, its own read goes out (1)
    await poll();                                           // a newer read (2) answers first
    await act(async () => calls[2].ok());
    expect(shown()).toBe(true);
    await act(async () => calls[1].signedOut());            // the older one's 402, late: the plan stays
    expect(shown()).toBe(true);
    expect(screen.queryByTestId("deep-link-sign-in")).toBeNull();

    await poll();                                           // a read (3) left out ...
    await poll();
    await act(async () => calls[4].signedOut());            // ... while the newest (4) finds the sign-in gone
    expect(screen.getByTestId("deep-link-sign-in")).toBeTruthy();
    await act(async () => fireEvent.click(screen.getByRole("button", { name: "Sign in" })));
    await act(async () => {
      store.dispatch({ type: "stream", message: { type: "event", id: 1, ts: 0, kind: "job.done", repo_root: null, root_id: null, agent_id: null, workspace_id: null, task_id: null, payload: { job: "j1" } } });
    });
    await act(async () => calls[5].ok());
    await act(async () => calls[6].ok());
    expect(shown()).toBe(true);
    await act(async () => calls[3].signedOut());            // from before the sign-in: the plan stays
    expect(shown()).toBe(true);
    expect(screen.queryByTestId("deep-link-sign-in")).toBeNull();
  } finally {
    vi.useRealTimers();
  }
});
