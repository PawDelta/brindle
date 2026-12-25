import { isTauri } from "@tauri-apps/api/core";
import { act, cleanup, fireEvent, screen, waitFor, within } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";
import App from "../../App";
import { oauthLoopback } from "../../api/loopback";
import { openExternal } from "../../api/open";
import { ONBOARDED_KEY } from "../../api/providers";
import { FakeDaemon } from "../../test/fakeDaemon";
import { connectDaemon, renderApp } from "../../test/harness";
import { MEDIA_KEY, mediaEnabled, setMediaEnabled, syncMediaEnabled } from "../enabled";
import { disconnectMediaServer, signInToMediaServer } from "../serverSignIn";
import { handleMediaConnectLink, resetOfficialConnect } from "./officialConnect";

vi.mock("../../components/PtyTerminal", () => import("../../test/panes"));
vi.mock("@tauri-apps/api/core", async (original) => ({
  ...await original<typeof import("@tauri-apps/api/core")>(), isTauri: vi.fn(() => false),
}));
vi.mock("../../api/open", async (original) => ({ ...await original<typeof import("../../api/open")>(), openExternal: vi.fn() }));
vi.mock("../../api/loopback", async (original) => ({
  ...await original<typeof import("../../api/loopback")>(),
  oauthLoopback: { listen: vi.fn(async () => 5199), wait: vi.fn(), cancel: vi.fn() },
}));

afterEach(() => {
  cleanup();
  resetOfficialConnect();
  vi.clearAllMocks();
  vi.mocked(isTauri).mockReturnValue(false);
  localStorage.clear();
});

const state = "s".repeat(43);
const networkPage = "https://network.example/login";
const account = { account_id: "server", platform: "bluesky", handle: "@server", status: "connected" } as const;
const signedOut = () => Response.json({ error: { code: "signed_out" } }, { status: 403 });
const queueMessage = "2 posts are still scheduled on this Mac. Send or cancel them first.";
const serverPhrase = "the server's saved phrase";
const hostedPost = "Post from the hosted store";
const localPost = "Winter Blend is back";
const phase = (value: string) => document.querySelector(`[data-connect-state="${value}"]`);

async function open(view: "accounts" | "setup" | "insights" | "today" | "settings", outcome?: "signed-out" | "queue" | "expired" | "forbidden" | "same-store" | "connected-replacement" | "load-expired" | "already-enabled" | "hosted-on" | "refused-off" | "refused-on" | "disconnect-refused", exchangeGate?: Promise<void>) {
  localStorage.setItem(ONBOARDED_KEY, "1");
  localStorage.setItem(MEDIA_KEY, "1");
  const daemon = new FakeDaemon({ repos: [], sessions: [], workspaces: [] });
  daemon.mediaOn = true;
  daemon.mediaNoAccounts = true;
  if (view === "today") daemon.mediaToday = { ...daemon.mediaToday, posts: [], issues: [{ kind: "drafting" }] };
  daemon.mediaOfficial = [];
  daemon.mediaSetup = { ...daemon.mediaSetup, done: !!exchangeGate, accounts: [{ id: "local", platform: "bluesky", handle: "@local" }] };
  if (outcome === "same-store") {
    daemon.mediaSetup.accounts.push({ id: "x-first", platform: "x", handle: "@first" });
    daemon.mediaOfficial = [{ ...account, handle: "@local", status: "needs_reconnect" }];
  }
  let exchanges = 0;
  let saved = outcome === "disconnect-refused";
  let refuseHostedWrite = outcome === "refused-off" || outcome === "refused-on";
  let enabledDuringExchange: boolean | undefined;
  const networks: string[] = [];
  const fetch = daemon.fetch;
  daemon.fetch = async (url, init) => {
    if ((outcome === "already-enabled" || (saved && refuseHostedWrite)) &&
      new URL(String(url)).pathname === "/v1/media/switch" && init?.method === "PUT") {
      return Response.json({ error: { code: "unavailable" } }, { status: 503 });
    }
    if (outcome === "load-expired" && !saved &&
      ["/v1/media/accounts", "/v1/media/setup", "/v1/media/calendar", "/v1/media/insights", "/v1/media/today"].includes(new URL(String(url)).pathname)) return signedOut();
    if (String(url).endsWith("/v1/media/server/session")) {
      if (init?.method === "DELETE") {
        await exchangeGate;
        return Response.json({ error: { code: "unavailable" } }, { status: 503 });
      }
      if (init?.method !== "POST") return Response.json({ available: true, connected: saved });
      exchanges++;
      if (exchangeGate) await exchangeGate;
      if (outcome === "queue") return Response.json({ error: { code: "conflict", message: queueMessage } }, { status: 409 });
      saved = true;
      daemon.mediaOn = outcome === "already-enabled" || outcome === "hosted-on" || outcome === "refused-off";
      const post = daemon.mediaCalendar.posts.find((item) => item.title === localPost)!;
      daemon.mediaCalendar.posts = [{ ...post, title: hostedPost, short: hostedPost, text: hostedPost }];
      if (outcome !== "same-store") daemon.mediaSetup = { ...daemon.mediaSetup, accounts: [], done: true, neverSay: [serverPhrase] };
      if (outcome === "forbidden" || outcome === "connected-replacement" || outcome === "load-expired") daemon.mediaOfficial = [account];
      await syncMediaEnabled(client);
      enabledDuringExchange = mediaEnabled();
      return Response.json({ available: true, connected: true });
    }
    return fetch(url, init);
  };
  daemon.mediaConnectRoute = (_method, path) => {
    if (path.endsWith("/finish")) {
      if (outcome === "expired" && !exchanges) return signedOut();
      const connected = outcome === "same-store" ? { ...account, handle: "@local" } : account;
      daemon.mediaOfficial = [connected];
      return Response.json({ account: connected });
    }
    networks.push(path.split("/").at(-1)!);
    if ((!exchanges && outcome !== "expired") || outcome === "signed-out") return signedOut();
    if (outcome === "forbidden") return Response.json({ error: { code: "connect_forbidden" } }, { status: 403 });
    return Response.json({ authorize_url: networkPage, state, session: "session", expires_at: Math.ceil(Date.now() / 1000) + 60 });
  };
  let reply!: (query: string) => void;
  const callback = new Promise<string>((resolve) => { reply = resolve; });
  vi.mocked(oauthLoopback.wait).mockReturnValue(callback);
  const { client, store, sync } = connectDaemon(daemon);
  await act(async () => {
    renderApp(<App store={store} client={client} refresh={sync.refresh} initialRoute={view === "settings" ? { screen: "settings", tab: "general" } : {
      screen: "media", view, item: outcome === "same-store" ? "x-first" : undefined,
    }} />);
  });
  return {
    client, store, daemon, networks, exchanges: () => exchanges, enabledDuringExchange: () => enabledDuringExchange,
    allowHostedWrite() { refuseHostedWrite = false; },
    async answer() {
      const url = vi.mocked(openExternal).mock.calls.map(([href]) => new URL(href))
        .find((page) => page.hostname === "encore.getbrindle.io")!;
      const redirect = new URL(url.searchParams.get("redirect_uri")!);
      redirect.searchParams.set("code", "from-browser");
      await act(async () => reply(redirect.search.slice(1)));
    },
  };
}

it("loads Accounts in place after one click to renew its expired Encore sign-in", async () => {
  const flow = await open("accounts", "load-expired");
  const alert = screen.getByRole("alert");
  const [signIn] = within(alert).getAllByRole("button");
  expect(signIn).toBe(within(alert).getByRole("button", { name: "Sign in to Encore" }));
  expect(within(alert).getAllByRole("button")).toHaveLength(1);
  expect(screen.queryByText("@local")).toBeNull();
  fireEvent.click(signIn);
  fireEvent.click(signIn);
  await waitFor(() => expect(oauthLoopback.wait).toHaveBeenCalledOnce());
  expect(screen.getByRole("button", { name: "Cancel" })).toBeTruthy();
  await flow.answer();

  expect(await screen.findByRole("region", { name: "@server details" })).toBeTruthy();
  expect(flow.exchanges()).toBe(1);
  expect(openExternal).toHaveBeenCalledOnce();
  expect(flow.daemon.mediaOn).toBe(true);
  fireEvent.click(screen.getByRole("button", { name: "Add account" }));
  expect(await screen.findByRole("button", { name: "Start drafting" })).toBeTruthy();
});

it("enables Insights drafting after one click to renew Encore sign-in", async () => {
  const flow = await open("insights", "load-expired");
  fireEvent.click(screen.getByRole("button", { name: "Sign in to Encore" }));
  await waitFor(() => expect(oauthLoopback.wait).toHaveBeenCalledOnce());
  await flow.answer();

  const buttons = await screen.findAllByRole<HTMLButtonElement>("button", { name: "Post more like this" });
  expect(buttons.every((button) => !button.disabled)).toBe(true);
});

it("keeps the one click Today sign-in open while a reconnect re-reads the screen", async () => {
  const flow = await open("today", "load-expired");
  fireEvent.click(screen.getByRole("button", { name: "Sign in to Encore" }));
  await waitFor(() => expect(oauthLoopback.wait).toHaveBeenCalledOnce());
  const read = flow.client.mediaToday.bind(flow.client);
  let finish!: () => void;
  const response = new Promise<void>((resolve) => { finish = resolve; });
  const reconnected = vi.spyOn(flow.client, "mediaToday").mockImplementationOnce(() => response.then(read));
  await act(async () => {
    flow.store.dispatch({ type: "connection", state: "connecting" });
    flow.store.dispatch({ type: "connection", state: "open" });
  });
  expect(reconnected).toHaveBeenCalledOnce();
  const cancel = screen.queryByRole("button", { name: "Cancel" });
  await act(async () => finish());
  expect(cancel).toBeTruthy();
  await flow.answer();
  expect(flow.exchanges()).toBe(1);
});

it("cancels the one click Accounts sign-in before the callback can exchange a session", async () => {
  const flow = await open("accounts", "load-expired");
  fireEvent.click(screen.getByRole("button", { name: "Sign in to Encore" }));
  await waitFor(() => expect(oauthLoopback.wait).toHaveBeenCalledOnce());
  fireEvent.click(screen.getByRole("button", { name: "Cancel" }));
  await flow.answer();

  expect(flow.exchanges()).toBe(0);
  expect(await screen.findByRole("button", { name: "Sign in to Encore" })).toBeTruthy();
});

it.each(["accounts", "setup"] as const)("connects Bluesky from %s in one click when Encore is signed out", async (view) => {
  const flow = await open(view);
  const button = screen.getByRole("button", { name: /Continue with Bluesky/ });
  fireEvent.click(button);
  fireEvent.click(button);
  await waitFor(() => expect(oauthLoopback.wait).toHaveBeenCalledOnce());
  expect(phase("signing-in")).toBeTruthy();
  if (view === "setup") fireEvent.click(screen.getByRole("button", { name: "Sign in with X" }));
  expect(flow.networks).toEqual(["bluesky"]);

  await flow.answer();
  await waitFor(() => expect(phase("waiting")).toBeTruthy());
  await waitFor(() => expect(screen.queryByText("@local")).toBeNull());
  expect(phase("waiting")).toBeTruthy();
  expect(flow.exchanges()).toBe(1);
  expect(flow.networks).toEqual(["bluesky", "bluesky"]);
  expect(vi.mocked(openExternal).mock.calls.map(([url]) => new URL(url).hostname)).toEqual(["encore.getbrindle.io", "network.example"]);
  expect(flow.enabledDuringExchange()).toBe(true);
  expect(flow.daemon.mediaOn).toBe(true);
  expect(mediaEnabled()).toBe(true);

  await act(async () => { handleMediaConnectLink(`brindle://media/connect?state=${state}&code=accepted`); });
  const row = view === "accounts"
    ? await screen.findByRole("region", { name: "@server details" })
    : (await screen.findByText("@server")).closest("li")!;
  expect(within(row).getByText("Connected")).toBeTruthy();
  if (view === "setup") {
    fireEvent.click(screen.getByRole("button", { name: "Advanced" }));
    expect(screen.getByText(serverPhrase)).toBeTruthy();
  }
});

it("opens the network login when hosted Encore is already on and switch writes fail", async () => {
  const flow = await open("setup", "already-enabled");
  fireEvent.click(screen.getByRole("button", { name: /Continue with Bluesky/ }));
  await waitFor(() => expect(oauthLoopback.wait).toHaveBeenCalledOnce());
  await flow.answer();

  expect(openExternal).toHaveBeenLastCalledWith(networkPage);
  expect(phase("waiting")).toBeTruthy();
  expect(mediaEnabled()).toBe(true);
});

it.each(["cancel", "leave"] as const)("discards a hosted sign-in callback after %s", async (action) => {
  const flow = await open("setup");
  fireEvent.click(screen.getByRole("button", { name: /Continue with Bluesky/ }));
  await waitFor(() => expect(oauthLoopback.wait).toHaveBeenCalledOnce());
  fireEvent.click(screen.getByRole("button", { name: action === "cancel" ? "Cancel" : /^Calendar/ }));
  if (action === "cancel") expect(phase("cancelled")).toBeTruthy();
  expect(oauthLoopback.cancel).toHaveBeenCalledOnce();
  await flow.answer();
  expect(flow.exchanges()).toBe(0);
  expect(openExternal).toHaveBeenCalledOnce();
  expect(flow.networks).toEqual(["bluesky"]);
});

it.each(["signed-out", "queue"] as const)("stops after the server refuses with %s", async (outcome) => {
  const flow = await open("setup", outcome);
  fireEvent.click(screen.getByRole("button", { name: /Continue with Bluesky/ }));
  await waitFor(() => expect(oauthLoopback.wait).toHaveBeenCalledOnce());
  await flow.answer();
  const alert = await screen.findByRole("alert");
  if (outcome === "queue") expect(alert.textContent).toBe(queueMessage);
  else expect(alert.getAttribute("data-connect-state")).toBe("signed-out");
  expect(flow.exchanges()).toBe(1);
  expect(openExternal).toHaveBeenCalledOnce();
  expect(flow.networks).toEqual(outcome === "queue" ? ["bluesky"] : ["bluesky", "bluesky"]);
});

it("shows the network refusal when the local row was replaced by a connected server account", async () => {
  const flow = await open("setup", "forbidden");
  fireEvent.click(screen.getByRole("button", { name: /Continue with Bluesky/ }));
  await waitFor(() => expect(oauthLoopback.wait).toHaveBeenCalledOnce());
  await flow.answer();
  expect(screen.getByText("@server")).toBeTruthy();
  expect(phase("connect_forbidden")).toBeTruthy();
  expect(openExternal).toHaveBeenCalledOnce();
});

it("keeps the clicked Bluesky row selected after signing back into the same account store", async () => {
  const flow = await open("accounts", "same-store");
  fireEvent.click(screen.getByRole("button", { name: /@local/ }));
  fireEvent.click(screen.getByRole("button", { name: /Continue with Bluesky/ }));
  await waitFor(() => expect(oauthLoopback.wait).toHaveBeenCalledOnce());
  await flow.answer();

  const row = within(screen.getByRole("region", { name: "@local details" }));
  expect(row.getByRole("status").getAttribute("data-connect-state")).toBe("waiting");
  expect(row.getByRole("button", { name: "Cancel" })).toBeTruthy();
  await act(async () => { handleMediaConnectLink(`brindle://media/connect?state=${state}&code=accepted`); });
  expect(row.getByRole("status").getAttribute("data-connect-state")).toBe("connected");
});

it("prevents another Bluesky login while Set up is waiting on the detached login", async () => {
  const flow = await open("setup", "connected-replacement");
  fireEvent.click(screen.getByRole("button", { name: /Continue with Bluesky/ }));
  await waitFor(() => expect(oauthLoopback.wait).toHaveBeenCalledOnce());
  await flow.answer();
  expect(phase("waiting")).toBeTruthy();
  expect(screen.getByText("@server")).toBeTruthy();
  fireEvent.click(screen.getByRole("button", { name: "Add another Bluesky account" }));
  expect(await screen.findByRole("button", { name: "Cancel" })).toBeTruthy();
  expect(flow.networks).toEqual(["bluesky", "bluesky"]);
});

it.each(["hosted-on", "refused-off"] as const)("reconciles a completed Off with the hosted store (%s)", async (outcome) => {
  let release!: () => void;
  const exchangeGate = new Promise<void>((resolve) => { release = resolve; });
  const flow = await open("setup", outcome, exchangeGate);
  fireEvent.click(screen.getByRole("button", { name: /Continue with Bluesky/ }));
  await waitFor(() => expect(oauthLoopback.wait).toHaveBeenCalledOnce());
  await flow.answer();
  expect(phase("saving-session")).toBeTruthy();
  await act(() => setMediaEnabled(false, flow.client));
  expect(flow.daemon.mediaOn).toBe(false);
  expect(mediaEnabled()).toBe(false);

  await act(async () => release());
  expect(flow.daemon.mediaOn).toBe(outcome === "refused-off");
  expect(mediaEnabled()).toBe(flow.daemon.mediaOn);
  expect(openExternal).toHaveBeenCalledOnce();
  if (outcome === "refused-off") {
    const notice = within(screen.getByRole("alert"));
    fireEvent.click(notice.getByRole("button", { name: /settings/i }));
    const toggle = screen.getByRole("switch", { name: "Encore" });
    expect(toggle.getAttribute("aria-checked")).toBe("true");
    flow.allowHostedWrite();
    await act(async () => fireEvent.click(toggle));
    expect(toggle.getAttribute("aria-checked")).toBe("false");
    expect(flow.daemon.mediaOn).toBe(false);
    expect(screen.queryByRole("alert")).toBeNull();
  }
});

it("offers the Encore switch in Settings when sign-in saves a session but enabling fails", async () => {
  const flow = await open("setup", "refused-on");
  fireEvent.click(screen.getByRole("button", { name: /Continue with Bluesky/ }));
  await waitFor(() => expect(oauthLoopback.wait).toHaveBeenCalledOnce());
  await flow.answer();

  expect(flow.exchanges()).toBe(1);
  expect((await flow.client.mediaServerSession()).connected).toBe(true);
  expect(mediaEnabled()).toBe(false);
  expect(openExternal).toHaveBeenCalledOnce();
  const notice = within(screen.getByRole("alert"));
  fireEvent.click(notice.getByRole("button", { name: /settings/i }));
  const toggle = screen.getByRole("switch", { name: "Encore" });
  expect(toggle.getAttribute("aria-checked")).toBe("false");
  flow.allowHostedWrite();
  await act(async () => fireEvent.click(toggle));
  expect(flow.daemon.mediaOn).toBe(true);
  expect(toggle.getAttribute("aria-checked")).toBe("true");
  expect(screen.queryByRole("alert")).toBeNull();
  expect(flow.exchanges()).toBe(1);
  expect(openExternal).toHaveBeenCalledOnce();
});

it("reports a refused enable when connecting from Settings with Encore on", async () => {
  vi.mocked(isTauri).mockReturnValue(true);
  const flow = await open("settings", "refused-on");
  fireEvent.click(await screen.findByRole("button", { name: "Connect to Encore" }));
  await waitFor(() => expect(oauthLoopback.wait).toHaveBeenCalledOnce());
  expect(screen.getByRole("button", { name: "Cancel" })).toBeTruthy();
  await flow.answer();

  expect((await flow.client.mediaServerSession()).connected).toBe(true);
  expect(screen.getByRole("switch", { name: "Encore" }).getAttribute("aria-checked")).toBe("false");
  expect(document.querySelector('[data-media-switch-failure][role="alert"]')).toBeTruthy();
});

it("blocks Today's old draft action after the daemon changes stores and while the switch read is pending", async () => {
  const flow = await open("today", "hosted-on");
  const posts = within(await screen.findByRole("region", { name: "Posts" }));
  const rerun = posts.getByRole("button", { name: "Try again" });
  let finishRead!: () => void;
  const readGate = new Promise<void>((resolve) => { finishRead = resolve; });
  const read = flow.client.mediaSwitch.bind(flow.client);
  const pendingRead = vi.spyOn(flow.client, "mediaSwitch").mockImplementationOnce(async () => {
    await readGate;
    return read();
  });
  const signingIn = signInToMediaServer(flow.client, new AbortController().signal);
  await waitFor(() => expect(oauthLoopback.wait).toHaveBeenCalledOnce());
  await flow.answer();
  expect((await flow.client.mediaServerSession()).connected).toBe(true);
  try {
    expect(pendingRead).toHaveBeenCalledOnce();
    await act(async () => fireEvent.click(rerun));
    expect(flow.daemon.mediaToday.issues).toEqual([{ kind: "drafting" }]);
    expect(screen.queryByRole("region", { name: "Posts" })).toBeNull();
    expect(document.querySelector('[data-screen-state][role="status"]')).toBeTruthy();
  } finally {
    await act(async () => { finishRead(); await signingIn; });
  }
});

it("restores unsaved Calendar writing after a disconnect fails", async () => {
  let release!: () => void;
  const gate = new Promise<void>((resolve) => { release = resolve; });
  const flow = await open("today", "disconnect-refused", gate);
  fireEvent.click(screen.getByRole("button", { name: /^Calendar/ }));
  fireEvent.click(await screen.findByRole("button", { name: "Write a post" }));
  const words = screen.getByRole<HTMLTextAreaElement>("textbox", { name: "Post text for Bluesky" });
  fireEvent.change(words, { target: { value: "Unsaved calendar writing" } });
  const done = disconnectMediaServer(flow.client).catch((error) => error);
  try {
    await act(async () => {});
    expect(screen.queryByRole("textbox", { name: "Post text for Bluesky" })).toBeNull();
    expect(document.querySelector('[data-screen-state][role="status"]')).toBeTruthy();
  } finally {
    await act(async () => { release(); await done; });
  }
  expect(await done).toMatchObject({ code: "unavailable" });
  expect(screen.getByRole<HTMLTextAreaElement>("textbox", { name: "Post text for Bluesky" }).value).toBe("Unsaved calendar writing");
});

it("keeps Sources unavailable until a pending disconnect fails", async () => {
  let release!: () => void;
  const gate = new Promise<void>((resolve) => { release = resolve; });
  const flow = await open("today", "disconnect-refused", gate);
  flow.daemon.mediaRules.s4 = "Keep the source rule from the current store";
  const done = disconnectMediaServer(flow.client).catch((error) => error);
  try {
    await act(async () => fireEvent.click(screen.getByRole("button", { name: "Sources" })));
    expect(screen.queryByRole("textbox", { name: "Rule" })).toBeNull();
  } finally {
    await act(async () => { release(); await done; });
  }

  expect(await done).toMatchObject({ code: "unavailable" });
  expect(screen.queryByRole<HTMLInputElement>("textbox", { name: "Rule" })?.value).toBe(flow.daemon.mediaRules.s4);
});

it("shows a refused switch press from Settings and keeps the engine's reported state", async () => {
  const flow = await open("settings", "already-enabled");
  const toggle = screen.getByRole("switch", { name: "Encore" });
  await act(async () => fireEvent.click(toggle));

  expect(flow.daemon.mediaOn).toBe(true);
  expect(toggle.getAttribute("aria-checked")).toBe("true");
  expect(screen.getByRole("alert")).toBeTruthy();
  expect(openExternal).not.toHaveBeenCalled();
});

it("completes a submitted session exchange after navigation without opening the network page", async () => {
  let release!: () => void;
  const exchangeGate = new Promise<void>((resolve) => { release = resolve; });
  const flow = await open("setup", undefined, exchangeGate);
  let finishOldRead!: () => void;
  const oldRead = new Promise<void>((resolve) => { finishOldRead = resolve; });
  const read = flow.client.mediaCalendar.bind(flow.client);
  const pendingRead = vi.spyOn(flow.client, "mediaCalendar").mockImplementationOnce(async () => {
    const old = await read();
    await oldRead;
    return old;
  });
  await act(async () => fireEvent.click(screen.getByRole("button", { name: "Set up" })));
  expect(pendingRead).toHaveBeenCalledOnce();
  const start = screen.getByRole<HTMLButtonElement>("button", { name: /Start drafting/ });
  expect(start.disabled).toBe(false);
  fireEvent.click(screen.getByRole("button", { name: /Continue with Bluesky/ }));
  await waitFor(() => expect(oauthLoopback.wait).toHaveBeenCalledOnce());
  await flow.answer();
  expect(phase("saving-session")).toBeTruthy();
  expect(screen.queryByRole("button", { name: "Cancel" })).toBeNull();
  expect(start.disabled).toBe(true);
  fireEvent.click(screen.getByRole("button", { name: /^Calendar/ }));
  expect(document.querySelector('[data-screen-state][role="status"]')).toBeTruthy();
  expect(screen.queryByRole("button", { name: "Write a post" })).toBeNull();
  expect(pendingRead).toHaveBeenCalledOnce();
  await act(async () => release());
  expect(screen.getByText(hostedPost)).toBeTruthy();
  await act(async () => finishOldRead());
  expect(screen.getByText(hostedPost)).toBeTruthy();
  expect(screen.queryByText(localPost)).toBeNull();
  fireEvent.click(screen.getByRole("button", { name: "Accounts" }));
  fireEvent.click(await screen.findByRole("button", { name: "Add account" }));
  await waitFor(() => expect(phase("cancelled")).toBeTruthy());
  expect(flow.exchanges()).toBe(1);
  expect(mediaEnabled()).toBe(true);
  expect(openExternal).toHaveBeenCalledOnce();
});

it("refreshes Calendar after leaving a submitted sign-in from an expired screen", async () => {
  let release!: () => void;
  const exchangeGate = new Promise<void>((resolve) => { release = resolve; });
  const flow = await open("accounts", "load-expired", exchangeGate);
  fireEvent.click(await screen.findByRole("button", { name: "Sign in to Encore" }));
  await waitFor(() => expect(oauthLoopback.wait).toHaveBeenCalledOnce());
  await flow.answer();
  expect(flow.exchanges()).toBe(1);
  fireEvent.click(screen.getByRole("button", { name: /^Calendar/ }));
  expect(document.querySelector('[data-screen-state][role="status"]')).toBeTruthy();
  expect(screen.queryByRole("button", { name: "Sign in to Encore" })).toBeNull();
  await act(async () => release());
  expect(screen.getByText(hostedPost)).toBeTruthy();
  expect(openExternal).toHaveBeenCalledOnce();
});

it.each(["stayed", "left", "returned"])("recovers a session that expired during network login depending on navigation (%s)", async (navigation) => {
  const flow = await open("accounts", "expired");
  fireEvent.click(screen.getByRole("button", { name: /Continue with Bluesky/ }));
  await waitFor(() => expect(phase("waiting")).toBeTruthy());
  if (navigation !== "stayed") fireEvent.click(screen.getByRole("button", { name: /^Calendar/ }));
  if (navigation === "returned") fireEvent.click(screen.getByRole("button", { name: "Accounts" }));
  await act(async () => { handleMediaConnectLink(`brindle://media/connect?state=${state}&code=accepted`); });
  if (navigation === "left") {
    expect(oauthLoopback.listen).not.toHaveBeenCalled();
    expect(openExternal).toHaveBeenCalledOnce();
    return;
  }
  await waitFor(() => expect(oauthLoopback.wait).toHaveBeenCalledOnce());
  await flow.answer();
  await waitFor(() => expect(phase("waiting")).toBeTruthy());
  expect(flow.exchanges()).toBe(1);
  expect(flow.networks).toEqual(["bluesky", "bluesky"]);
});
