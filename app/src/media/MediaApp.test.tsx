import { connectDaemon, renderApp } from "../test/harness";
import { act, cleanup, fireEvent, screen, waitFor, within } from "@testing-library/react";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import App from "../App";
import { DaemonError } from "../api/errors";
import type { SessionDTO } from "../api/schema";
import { ONBOARDED_KEY } from "../api/providers";
import { FakeDaemon } from "../test/fakeDaemon";
import { REPO, root } from "../test/fixtures";
import { MEDIA_KEY, syncMediaStore } from "./enabled";
import { handleMediaConnectLink } from "./connect/officialConnect";
import { holdMediaStore } from "./serverClient";
import { disconnectMediaServer } from "./serverSignIn";
import { automationData, automationOffer as OFFER } from "../test/mediaOutreach";

vi.mock("../components/PtyTerminal", () => import("../test/panes"));
vi.mock("../api/open", async (original) => ({ ...await original<typeof import("../api/open")>(), openExternal: async () => {} }));

beforeEach(() => {
  localStorage.clear();
  localStorage.setItem(ONBOARDED_KEY, "1");
});
afterEach(() => {
  cleanup();
  holdMediaStore(new FakeDaemon().client(), undefined);      // every fake daemon has the same address
});

const session: SessionDTO = { id: "sup1", workspace_id: "proj", profile: "supervisor", status: "idle", mode: "interactive", created_at: Date.now() / 1000 - 600, goal: "Ship ls --json" };

function mediaDaemon() {
  const daemon = new FakeDaemon({ repos: [{ repo_root: REPO, name: "proj" }], sessions: [session], workspaces: [root] });
  daemon.mediaOn = localStorage.getItem(MEDIA_KEY) === "1";   // the engine's switch, as the test set it
  daemon.mediaAutomation = structuredClone({ ...automationData, offers: [OFFER] });
  return daemon;
}

function show(route: Parameters<typeof App>[0]["initialRoute"], daemon = mediaDaemon(), client = daemon.client()) {
  const { store, sync } = connectDaemon(daemon, client);
  renderApp(<App store={store} client={client} refresh={sync.refresh} initialRoute={route} />);
  return daemon;
}

function open(route: Parameters<typeof App>[0]["initialRoute"]) {
  show(route);
  return screen.findByRole("complementary", { name: "Sidebar" });
}

it("keeps Media out of the app while its switch is off, even on its route", async () => {
  const side = await open({ screen: "media" });
  expect(within(side).queryByTestId("product-switch")).toBeNull();
  expect(document.querySelector("[data-media]")).toBeNull();
});

it("shows a failed draft pass as one Today row and clears it after another pass", async () => {
  localStorage.setItem(MEDIA_KEY, "1");
  const daemon = mediaDaemon();
  daemon.mediaToday = { ...daemon.mediaToday, posts: [], events: [], issues: [{ kind: "drafting" }] };
  show({ screen: "media", view: "today" }, daemon);

  const posts = within(await screen.findByRole("region", { name: "Posts" }));
  const [row] = posts.getAllByRole("listitem");
  fireEvent.click(within(row).getByRole("button", { name: "Try again" }));
  await waitFor(() => expect(posts.queryByRole("listitem")).toBeNull());
});

it.each([false, true])("opens the expired account from Today when the account list fails: %s", async (listFails) => {
  localStorage.setItem(MEDIA_KEY, "1");
  const daemon = mediaDaemon();
  daemon.mediaSetup = { ...daemon.mediaSetup, done: true, accounts: [
    { id: "other", platform: "x", handle: "@other" }, { id: "expired", platform: "bluesky", handle: "@expired" },
  ] };
  daemon.mediaOfficial = [];
  daemon.mediaOfficialUnavailable = listFails;
  daemon.mediaToday = { ...daemon.mediaToday, posts: [], issues: [
    { kind: "account", accountId: "expired", platform: "bluesky", handle: "@expired", disconnected: false },
  ] };
  daemon.mediaPauses.expired = { accountId: "expired", kind: "sign-in", date: "Today", reason: "Sign-in expired", at: "now", canReconnect: "You", held: [], more: [], told: [] };
  show({ screen: "media", view: "today" }, daemon);

  const [row] = within(await screen.findByRole("region", { name: "Posts" })).getAllByRole("listitem");
  fireEvent.click(within(row).getByRole("button", { name: "Reconnect" }));
  const details = await screen.findByRole("region", { name: "@expired details" });
  if (listFails) {
    expect(await screen.findByRole("alert")).toBeTruthy();
    expect(details.querySelector("[data-state=unknown]")).toBeTruthy();
  } else {
    expect(await within(details).findByRole("button", { name: /Continue with Bluesky/ })).toBeTruthy();
    expect(details.querySelector("[data-state=not-connected]")).toBeTruthy();
  }
  expect(within(details).getByRole("button", { name: "Resume" })).toBeTruthy();
});

it.each([
  ["the person paused", true, "paused"],
  ["the network locked", false, "reconnect"],
] as const)("offers sign-in only when it helps an account %s", async (_who, pausedHere, state) => {
  localStorage.setItem(MEDIA_KEY, "1");
  const daemon = mediaDaemon();
  daemon.mediaSetup = { ...daemon.mediaSetup, done: true, accounts: [{ id: "own", platform: "bluesky", handle: "@own" }] };
  daemon.mediaOfficial = [{ account_id: "server", platform: "bluesky", handle: "@own", status: "paused" }];
  if (pausedHere) daemon.mediaPauses.own = { accountId: "own", kind: "manual", date: "Today", reason: "", at: "now", canReconnect: "You", held: [], more: [], told: [] };
  show({ screen: "media", view: "accounts", item: "own" }, daemon);

  const details = await screen.findByRole("region", { name: "@own details" });
  await waitFor(() => expect(details.querySelector(`[data-state=${state}]`)).toBeTruthy());
  expect(within(details).queryByRole("button", { name: /Continue with Bluesky/ }) === null).toBe(pausedHere);
});

it("drops a finished login's status once the account needs signing in again", async () => {
  localStorage.setItem(MEDIA_KEY, "1");
  const daemon = mediaDaemon();
  daemon.mediaSetup = { ...daemon.mediaSetup, done: true, accounts: [{ id: "own", platform: "bluesky", handle: "@own" }] };
  daemon.mediaOfficial = [];
  const state = "s".repeat(43);
  daemon.mediaConnectRoute = (_method, path) => {
    if (!path.endsWith("/finish")) return Response.json({ authorize_url: "https://network.example/login", expires_at: Math.ceil(Date.now() / 1000) + 60, state, session: "session" });
    const account = { account_id: "server", platform: "bluesky" as const, handle: "@own", status: "connected" as const };
    daemon.mediaOfficial = [account];
    daemon.mediaServerIds.own = account.account_id;
    return Response.json({ account });
  };
  show({ screen: "media", view: "accounts", item: "own" }, daemon);
  const details = async () => within(await screen.findByRole("region", { name: "@own details" }));
  fireEvent.click(await (await details()).findByRole("button", { name: /Continue with Bluesky/ }));
  await waitFor(() => expect(screen.getByRole("status").getAttribute("data-connect-state")).toBe("waiting"));
  act(() => { handleMediaConnectLink(`brindle://media/connect?state=${state}&code=accepted`); });
  await waitFor(() => expect(screen.getByRole("status").getAttribute("data-connect-state")).toBe("connected"));

  // the network ends the sign-in while another page is open: coming back shows it
  fireEvent.click(screen.getByRole("button", { name: /^Calendar/ }));
  daemon.mediaOfficial = [{ account_id: "server", platform: "bluesky", handle: "@own", status: "needs_reconnect" }];
  fireEvent.click(screen.getByRole("button", { name: "Accounts" }));
  await (await details()).findByRole("button", { name: /Continue with Bluesky/ });
  await waitFor(() => expect(screen.queryByRole("status")).toBeNull());

  // connected again, then the server can't be asked: what it said before isn't shown as still true
  const visit = async (shown: string) => {
    fireEvent.click(screen.getByRole("button", { name: /^Calendar/ }));
    fireEvent.click(screen.getByRole("button", { name: "Accounts" }));
    await waitFor(() => expect(screen.getByRole("region", { name: "@own details" }).querySelector(`[data-state=${shown}]`)).toBeTruthy());
  };
  daemon.mediaOfficial = [
    { account_id: "server", platform: "bluesky", handle: "@own", status: "connected" },
    { account_id: "namesake", platform: "bluesky", handle: "@own", status: "connected" },
  ];
  await visit("connected");
  expect(within(screen.getByRole("region", { name: "Bluesky" })).getAllByRole("button", { name: /@own/ })).toHaveLength(2);
  // The local row keeps its own pause while the two server accounts coexist.
  daemon.mediaPauses.own = { accountId: "own", kind: "manual", date: "Today", reason: "", at: "now", canReconnect: "You", held: [], more: [], told: [] };
  await visit("paused");

  daemon.mediaOfficial = [{ account_id: "namesake", platform: "bluesky", handle: "@own", status: "connected" }];
  await visit("not-connected");
  const rows = within(screen.getByRole("region", { name: "Bluesky" })).getAllByRole("button", { name: /@own/ });
  expect(rows).toHaveLength(2);
  const survivor = rows.find((row) => row.querySelector("[data-state=connected]"));
  expect(survivor).toBeDefined();
  fireEvent.click(survivor!);
  expect((await details()).queryByRole("button", { name: /^(Pause|Resume)$/ })).toBeNull();
  await waitFor(() => expect(screen.queryByRole("status")).toBeNull());
  daemon.mediaOfficialUnavailable = true;
  await visit("unknown");
  expect(screen.queryByRole("status")).toBeNull();

  // Renamed on its network: its own row takes the new handle, though the account list still has the old one.
  daemon.mediaOfficialUnavailable = false;
  daemon.mediaOfficial = [{ account_id: "server", platform: "bluesky", handle: "@renamed", status: "connected" }];
  fireEvent.click(screen.getByRole("button", { name: /^Calendar/ }));
  fireEvent.click(screen.getByRole("button", { name: "Accounts" }));
  await screen.findByRole("region", { name: "@renamed details" });
  expect(within(screen.getByRole("region", { name: "Bluesky" })).queryByRole("button", { name: /@own/ })).toBeNull();
});

it("opens Set up with a disconnected handle and leaves it disconnected if sign-in is unavailable", async () => {
  localStorage.setItem(MEDIA_KEY, "1");
  const daemon = mediaDaemon();
  daemon.mediaSetup = { ...daemon.mediaSetup, done: true, accounts: [{ id: "other", platform: "bluesky", handle: "@other" }] };
  daemon.mediaToday = { ...daemon.mediaToday, posts: [], issues: [
    { kind: "account", accountId: "gone", platform: "bluesky", handle: "@gone", disconnected: true },
  ] };
  show({ screen: "media", view: "today" }, daemon);

  const [row] = within(await screen.findByRole("region", { name: "Posts" })).getAllByRole("listitem");
  fireEvent.click(within(row).getByRole("button", { name: "Reconnect" }));
  const handle = await screen.findByText("@gone");
  fireEvent.click(within(handle.closest("li")!).getByRole("button", { name: /Continue with Bluesky/ }));
  expect((await screen.findByRole("alert")).getAttribute("data-connect-state")).toBe("sign-in-failed");
  expect(daemon.mediaSetup.accounts.some((a) => a.handle === "@gone")).toBe(false);
});

it.each(["unclear", "failed"] as const)("opens and keeps a %s send from another day selectable", async (state) => {
  localStorage.setItem(MEDIA_KEY, "1");
  const daemon = mediaDaemon();
  const title = "This week's announcement";
  daemon.mediaToday = { ...daemon.mediaToday, posts: [], issues: [
    { kind: "delivery", deliveryId: "stuck", title, platform: "x", uncertain: state === "unclear" },
  ] };
  const old = { id: "stuck", draftId: "draft", dryRun: false, title, platform: "x" as const, day: "Mon", time: "10:00", state, detail: "", account: "@brand" };
  daemon.mediaResults.receipts = { ...daemon.mediaResults.receipts, today: "Wed", sends: [
    old, { ...old, id: "today", day: "Wed", title: "Today's post", state: "sent" },
  ] };
  show({ screen: "media", view: "today" }, daemon);

  const [row] = within(await screen.findByRole("region", { name: "Posts" })).getAllByRole("listitem");
  fireEvent.click(within(row).getByRole("button", { name: "Open" }));
  const detail = await screen.findByRole("complementary", { name: "Send" });
  expect(detail.getAttribute("data-state")).toBe(state);
  expect(within(detail).getByText(title)).toBeTruthy();
  const sends = within(screen.getByRole("region", { name: "Sends" }));
  fireEvent.click(sends.getByRole("button", { name: "Today's post" }));
  fireEvent.click(sends.getByRole("button", { name: title }));
  expect(screen.getByRole("complementary", { name: "Send" }).getAttribute("data-state")).toBe(state);
});

it("opens from the slim rail a Mac with no code project starts on", async () => {
  localStorage.setItem(MEDIA_KEY, "1");
  const daemon = new FakeDaemon({ repos: [], sessions: [], workspaces: [] });
  daemon.mediaOn = true;
  show({ screen: "new" }, daemon);
  const rail = await screen.findByTestId("slim-rail");
  fireEvent.click(within(rail).getByTestId("product-switch"));
  expect(document.activeElement).toBe(within(rail).getByTestId("product-dev"));
  fireEvent.keyDown(document.activeElement!, { key: "ArrowDown" });
  expect(document.activeElement).toBe(within(rail).getByTestId("product-encore"));
  fireEvent.click(within(rail).getByTestId("product-encore"));
  await screen.findByRole("navigation", { name: "Media" });
});

it("turns on from Settings › General: Media shows in the sidebar and its views open, and turning it off hides it again", async () => {
  const side = await open({ screen: "settings", tab: "general" });
  const media = await screen.findByRole("switch", { name: "Encore" });
  expect(media.getAttribute("aria-checked")).toBe("false");
  expect(within(side).queryByTestId("product-switch")).toBeNull();

  // on, then off, then on again: the sidebar's link follows the switch each time
  fireEvent.click(media);
  await waitFor(() => expect(media.getAttribute("aria-checked")).toBe("true"));
  expect(within(side).queryByTestId("product-switch")).toBeTruthy();
  fireEvent.click(media);
  await waitFor(() => expect(media.getAttribute("aria-checked")).toBe("false"));
  expect(within(side).queryByTestId("product-switch")).toBeNull();
  fireEvent.click(media);
  await waitFor(() => expect(media.getAttribute("aria-checked")).toBe("true"));
  fireEvent.click(within(side).getByRole("button", { name: "← Sessions" }));
  fireEvent.click(await within(side).findByTestId("product-switch"));
  fireEvent.click(within(side).getByTestId("product-encore"));
  const shown = await waitFor(() => {
    const el = document.querySelector<HTMLElement>("[data-media]");
    expect(el).toBeTruthy();
    return el!;
  });
  // Media's own sidebar carries the views, and each opens its own page
  const tabs = within(await screen.findByRole("navigation", { name: "Media" })).getAllByRole("button");
  expect(tabs[0].getAttribute("aria-current")).toBe("page");
  const titles: (string | null)[] = [];
  for (const tab of tabs) {
    fireEvent.click(tab);
    // a view draws once the engine has answered
    titles.push(await waitFor(() => {
      const h1 = shown.querySelector("h1");
      expect(h1).toBeTruthy();
      return h1!.textContent;
    }));
  }
  expect(new Set(titles).size).toBe(tabs.length);
});

it("keeps the sidebar when a screen fails to draw, and Back leaves it for one that opens", async () => {
  localStorage.setItem(MEDIA_KEY, "1");
  vi.spyOn(console, "error").mockImplementation(() => {});   // React reports the thrown render
  const daemon = mediaDaemon();
  daemon.mediaToday = {} as typeof daemon.mediaToday;   // Today cannot draw this
  // nor the editor this draft
  daemon.mediaCalendar.posts.push({ ...daemon.mediaCalendar.posts[0], id: "broken", status: "draft", thread: 1 as unknown as string[] });
  show({ screen: "media" }, daemon);
  await screen.findByRole("complementary", { name: "Media sidebar" });
  const failed = () => document.querySelector<HTMLElement>("[data-media] [role=alert]");
  const back = () => fireEvent.click(within(failed()!).getByRole("button", { name: "Back" }));
  await waitFor(() => expect(failed()).not.toBeNull());
  back();   // never to Today again, which is what failed
  expect(await screen.findByRole("heading", { level: 1, name: "Calendar" })).toBeTruthy();
  expect(failed()).toBeNull();

  const media = screen.getByRole("complementary", { name: "Media sidebar" });
  fireEvent.click(within(media).getByRole("button", { name: /Drafts/ }));
  fireEvent.click(within(await screen.findByRole("list", { name: "Saved drafts" })).getAllByRole("button")[0]);
  await waitFor(() => expect(failed()).not.toBeNull());
  back();
  expect(screen.getByRole("heading", { level: 1, name: "Drafts" })).toBeTruthy();
  expect(failed()).toBeNull();
  vi.restoreAllMocks();
});

it("searches what Media holds from its sidebar, and a hit opens the view it lives in", async () => {
  localStorage.setItem(MEDIA_KEY, "1");
  const daemon = mediaDaemon();
  const client = daemon.client();
  // The app takes the search away until the engine has said which store it uses: said before anything is typed.
  await syncMediaStore(client);
  show({ screen: "media" }, daemon, client);
  daemon.mediaHeldLaunches = [{
    id: "beta", title: "Beta", dateLabel: "", pinnedBy: "", pinnedOn: "", rule: "After release v2",
    handles: {}, release: { repo: "product", tag: "v2", state: "waiting", checkedAt: null, nextCheckAt: 0 },
    posts: [{
      id: "beta-post", time: "", title: "Beta announcement", body: "The beta is open.", kind: "text",
      status: "held", slots: [], previews: [], from: "Beta",
    }],
  }];
  const media = await screen.findByRole("complementary", { name: "Media sidebar" });
  fireEvent.change(within(media).getByRole("searchbox", { name: "Search Encore" }), { target: { value: "uploads" } });
  fireEvent.click(within(await screen.findByRole("listbox", { name: "Search results" })).getByRole("button", { name: /Uploads/ }));
  expect(within(media).getByRole("button", { name: /Sources/ }).getAttribute("aria-current")).toBe("page");
  expect(screen.queryByRole("listbox", { name: "Search results" })).toBeNull();
  // the hit itself is the selected source, not the view's default one
  expect(await screen.findByRole("complementary", { name: "Uploads rule" })).toBeTruthy();

  // the view stays mounted: a rule edited on the way is still there, and searching for the same source again
  // selects it again after another was picked by hand
  const search = () => within(media).getByRole("searchbox", { name: "Search Encore" });
  fireEvent.change(screen.getByLabelText("Rule"), { target: { value: "Edited rule" } });
  fireEvent.click(screen.getByRole("button", { name: /Customer email/ }));
  expect(screen.getByRole("complementary", { name: "Customer email rule" })).toBeTruthy();
  fireEvent.change(search(), { target: { value: "uploads" } });
  fireEvent.click(within(await screen.findByRole("listbox", { name: "Search results" })).getByRole("button", { name: /Uploads/ }));
  expect(await screen.findByRole("complementary", { name: "Uploads rule" })).toBeTruthy();
  expect((screen.getByLabelText("Rule") as HTMLInputElement).value).toBe("Edited rule");

  // a reply is drawn on Today: the hit opens it there, selected
  fireEvent.change(within(media).getByRole("searchbox", { name: "Search Encore" }), { target: { value: "replies drafted" } });
  fireEvent.click(within(await screen.findByRole("listbox", { name: "Search results" })).getByRole("button", { name: /replies drafted/ }));
  const reply = await screen.findByText("3 replies drafted", { selector: "li *" });
  expect(reply.closest("li")!.getAttribute("aria-current")).toBe("true");

  fireEvent.change(search(), { target: { value: "beta announcement" } });
  fireEvent.click(await within(await screen.findByRole("listbox", { name: "Search results" })).findByRole("button", { name: /Beta announcement/ }));
  expect((await screen.findByRole("button", { name: /Beta announcement/ })).getAttribute("aria-current")).toBe("true");

  // Enter opens the first hit, as a search box does
  fireEvent.change(search(), { target: { value: "uploads" } });
  fireEvent.keyDown(search(), { key: "Enter" });
  expect(await screen.findByRole("complementary", { name: "Uploads rule" })).toBeTruthy();
  expect(screen.queryByRole("listbox", { name: "Search results" })).toBeNull();

  // a click outside and Escape close the results, and the search field has focus again
  for (const dismiss of [() => fireEvent.click(document.body), () => fireEvent.keyDown(search(), { key: "Escape" })]) {
    search().blur();
    fireEvent.change(search(), { target: { value: "" } });
    fireEvent.change(search(), { target: { value: "uploads" } });
    expect(await screen.findByRole("listbox", { name: "Search results" })).toBeTruthy();
    dismiss();
    expect(screen.queryByRole("listbox", { name: "Search results" })).toBeNull();
    expect(document.activeElement).toBe(search());
  }

  // dismissed onto another control, then back by keyboard: the kept query shows its results again and Enter opens one
  fireEvent.click(within(media).getByRole("button", { name: "Today" }));
  search().blur();
  fireEvent.change(search(), { target: { value: "" } });
  fireEvent.change(search(), { target: { value: "uploads" } });
  const elsewhere = within(media).getByRole("button", { name: /Settings/ });
  act(() => elsewhere.focus());
  fireEvent.click(elsewhere);
  expect(screen.queryByRole("listbox", { name: "Search results" })).toBeNull();
  act(() => search().focus());
  expect(await screen.findByRole("listbox", { name: "Search results" })).toBeTruthy();
  fireEvent.keyDown(search(), { key: "Enter" });
  expect(await screen.findByRole("complementary", { name: "Uploads rule" })).toBeTruthy();
});

it("fills its sidebar from the engine, with none of the demo's names, counts or posts", async () => {
  localStorage.setItem(MEDIA_KEY, "1");
  const daemon = mediaDaemon();
  daemon.mediaTeam.people = [{ ...daemon.mediaTeam.people[0], name: "Robin Vale", role: "Owner" }];
  daemon.mediaToday.posts = [{ ...daemon.mediaToday.posts[0], id: "live-1", title: "Latte art evening" }];
  show({ screen: "media" }, daemon);
  const media = await screen.findByRole("complementary", { name: "Media sidebar" });
  await within(media).findByText("Robin Vale");
  // the name is the label alone: no number is made up beside it
  expect(within(media).getByRole("button", { name: "Today" })).toBeTruthy();
  fireEvent.change(within(media).getByRole("searchbox", { name: "Search Encore" }), { target: { value: "latte art" } });
  expect(await screen.findByRole("button", { name: /Latte art evening/ })).toBeTruthy();
});

it("shows Media's own sidebar in the Dev sidebar's place while Media is open, and the Dev sidebar again on going back", async () => {
  localStorage.setItem(MEDIA_KEY, "1");
  show({ screen: "media" });
  const media = await screen.findByRole("complementary", { name: "Media sidebar" });
  // one sidebar at a time: the Dev one is out of the way, and Media's nav is the only one on screen
  expect(screen.queryByRole("complementary", { name: "Sidebar" })).toBeNull();
  expect(screen.getAllByRole("navigation", { name: "Media" })).toHaveLength(1);
  expect(within(media).getByRole("button", { name: /Settings/ })).toBeTruthy();

  fireEvent.click(within(media).getByTestId("product-switch"));
  fireEvent.click(within(media).getByTestId("product-dev"));
  expect(await screen.findByRole("complementary", { name: "Sidebar" })).toBeTruthy();
  expect(screen.queryByRole("complementary", { name: "Media sidebar" })).toBeNull();
});

it("reads and writes through the daemon: the switch follows the engine, Sources loads from it, and only a changed rule is sent back", async () => {
  const daemon = new FakeDaemon({ repos: [{ repo_root: REPO, name: "proj" }], sessions: [session], workspaces: [root] });
  daemon.mediaOn = true;     // turned on in the engine (`brindle media on`), not in this app
  daemon.mediaRules["s4"] = "Only what the engine holds";     // not in the fixtures
  const { client, store, sync } = connectDaemon(daemon);
  renderApp(<App store={store} client={client} refresh={sync.refresh} initialRoute={{ screen: "media", view: "sources" }} />);
  expect(await screen.findByRole("complementary", { name: "Spring launch page rule" })).toBeTruthy();
  const rule = screen.getByLabelText("Rule") as HTMLInputElement;
  expect(rule.value).toBe("Only what the engine holds");

  // passing through the field writes nothing, even when the engine's rule has moved on since the screen read it
  daemon.mediaRules["s4"] = "Changed from another window";
  fireEvent.blur(rule);
  await act(async () => {});     // the save queue has run
  expect(daemon.mediaRuleAttempts).toBe(0);
  expect(screen.queryByRole("alert")).toBeNull();
  daemon.mediaRules["s4"] = "Only what the engine holds";

  // a save the engine words differently (it trims) is the baseline for the next one
  fireEvent.change(rule, { target: { value: "Background only " } });
  fireEvent.blur(rule);
  await waitFor(() => expect(daemon.mediaRules["s4"]).toBe("Background only"));
  // Enter saves too, without leaving the field by hand
  rule.focus();
  fireEvent.change(rule, { target: { value: "Ask me each time" } });
  fireEvent.keyDown(rule, { key: "Enter" });
  await waitFor(() => expect(daemon.mediaRules["s4"]).toBe("Ask me each time"));
  expect(screen.queryByRole("alert")).toBeNull();

  // the engine's switch turned off from a terminal: the app follows when the window comes back
  expect(document.querySelector("[data-media]")).toBeTruthy();
  daemon.mediaOn = false;
  window.dispatchEvent(new Event("focus"));
  await waitFor(() => expect(document.querySelector("[data-media]")).toBeNull());
});

function held<T>() {
  let release!: (v: T) => void;
  const promise = new Promise<T>((r) => { release = r; });
  return { promise, release };
}

it("shows the newest answer about the engine's switch whatever order the answers come in, and the person's own write over any read", async () => {
  const daemon = new FakeDaemon({ repos: [{ repo_root: REPO, name: "proj" }], sessions: [session], workspaces: [root] });
  const { client } = connectDaemon(daemon);
  const { syncMediaStore, setMediaEnabled, mediaEnabled } = await import("./enabled");
  localStorage.clear();
  const says = (enabled: boolean) => ({ available: true, connected: false, store: "local", enabled });

  // the first read saw off; a later one, after a change from a terminal, saw on and answers first
  const first = held<ReturnType<typeof says>>();
  const second = held<ReturnType<typeof says>>();
  const answers = [first.promise, second.promise];
  client.mediaServerSession = () => answers.shift()!;
  const a = syncMediaStore(client);
  const b = syncMediaStore(client);
  second.release(says(true));
  await b;
  first.release(says(false));
  await a;
  expect(mediaEnabled()).toBe(true);

  // A read begun before the write, or during it, can return the old value after the write completes.
  for (const begun of ["before", "during"]) {
    const oldRead = held<ReturnType<typeof says>>();
    client.mediaServerSession = () => oldRead.promise;
    const put = held<{ enabled: boolean }>();
    client.setMediaSwitch = () => put.promise;
    let stale = begun === "before" ? syncMediaStore(client) : undefined;
    const write = setMediaEnabled(false, client);
    await Promise.resolve();
    stale ??= syncMediaStore(client);
    put.release({ enabled: false });
    await write;
    expect(mediaEnabled()).toBe(false);
    oldRead.release(says(true));
    await stale;
    expect(mediaEnabled()).toBe(false);

    client.mediaServerSession = async () => says(true);
    await syncMediaStore(client);
    expect(mediaEnabled()).toBe(true);
  }

  client.mediaServerSession = async () => { throw new DaemonError("forbidden", "Not offered", 403); };
  await syncMediaStore(client);
  expect(mediaEnabled()).toBe(false);
});

/* Gives the daemon a server session, and keeps the store each Media write named. */
function withStore(daemon: FakeDaemon, session: () => Promise<Response> | Response) {
  const writes: [string, string | null][] = [];
  const fetch = daemon.fetch;
  daemon.fetch = async (url, init) => {
    const target = new URL(String(url));
    if (target.pathname === "/v1/media/server/session") return session();
    if (init?.method && init.method !== "GET" && target.pathname.startsWith("/v1/media/")) {
      writes.push([target.pathname, target.searchParams.get("_media_store")]);
    }
    return fetch(url, init);
  };
  return writes;
}

it.each([
  ["a team", "team", false],
  ["an older daemon's unnamed store", undefined, false],
  ["a team, once a failed check is made again", "team", true],
])("sends no Media write until the daemon first says which store it uses: %s", async (_which, store, failsFirst) => {
  const daemon = mediaDaemon();
  let answer = held<Response>();
  const session = vi.fn(() => answer.promise.then((response) => response.clone()));
  const writes = withStore(daemon, session);
  const client = daemon.client();
  show({ screen: "settings", tab: "general" }, daemon, client);
  await waitFor(() => expect(session).toHaveBeenCalled());
  const { setMediaEnabled } = await import("./enabled");

  let flipped!: Promise<boolean>;
  await act(async () => { flipped = setMediaEnabled(true, client); });
  await expect(client.addMediaSource("example.com")).rejects.toMatchObject({ code: "media_store_changing" });
  if (failsFirst) {
    const failed = answer;
    answer = held();
    await act(async () => { failed.release(Response.json({ error: { code: "unavailable", message: "" } }, { status: 503 })); });
    await waitFor(() => expect(document.querySelector("[data-store-unconfirmed]")).toBeTruthy());
    await act(async () => { window.dispatchEvent(new Event("focus")); });
  }
  expect(writes).toEqual([]);
  await act(async () => {
    answer.release(Response.json({ available: true, connected: !!store, store }));
    expect(await flipped).toBe(!failsFirst);
  });
  if (failsFirst) {
    expect(writes).toEqual([]);
    await act(async () => { expect(await setMediaEnabled(true, client)).toBe(true); });
  }
  expect(writes).toEqual([["/v1/media/switch", store ?? null]]);
});

it("reads a screen again when the store is first named, as what it read before may be another store's", async () => {
  localStorage.setItem(MEDIA_KEY, "1");
  const daemon = mediaDaemon();
  const source = (name: string) => ({ id: name, name, detail: "", kind: "site" as const, visibility: "public" as const, rule: "" });
  daemon.mediaAddedSources = [source("team-a.example")];
  const answer = held<Response>();
  const teamB = () => Response.json({ available: true, connected: true, store: "team-b", enabled: daemon.mediaOn });
  let named = false;
  const writes = withStore(daemon, () => named ? teamB() : answer.promise);
  const client = daemon.client();
  show({ screen: "media", view: "sources" }, daemon, client);
  await screen.findAllByText("team-a.example");      // loaded behind the notice, while the store is unknown
  await expect(client.addMediaSource("example.com")).rejects.toMatchObject({ code: "media_store_changing" });
  expect(writes).toEqual([]);

  daemon.mediaOn = false;
  daemon.mediaAddedSources = [source("team-b.example")];
  await act(async () => { answer.release(teamB()); });
  expect(document.querySelector("[data-media]")).toBeNull();
  named = true;
  daemon.mediaOn = true;
  await act(async () => { window.dispatchEvent(new Event("focus")); });
  await screen.findByText("team-b.example");
  expect(screen.queryByText("team-a.example")).toBeNull();
});

it("names the new store after another caller moves from a team with Encore on to one with it off", async () => {
  localStorage.setItem(MEDIA_KEY, "1");
  const daemon = mediaDaemon();
  let store = "team-a";
  const writes = withStore(daemon, () => Response.json({ available: true, connected: true, store, enabled: daemon.mediaOn }));
  show({ screen: "settings", tab: "general" }, daemon);
  const encore = () => screen.findByRole("switch", { name: "Encore" });
  await waitFor(async () => expect((await encore()).getAttribute("aria-checked")).toBe("true"));

  store = "team-b";
  daemon.mediaOn = false;
  await act(async () => { window.dispatchEvent(new Event("focus")); });
  await waitFor(async () => expect((await encore()).getAttribute("aria-checked")).toBe("false"));
  fireEvent.click(await encore());
  await waitFor(() => expect(writes).toEqual([["/v1/media/switch", "team-b"]]));
});

/* The Inbox with Media on, filtered to Media, where the automation offer waits. */
async function offerCard() {
  localStorage.setItem(MEDIA_KEY, "1");
  const daemon = mediaDaemon();
  const client = daemon.client();
  show({ screen: "inbox" }, daemon, client);
  fireEvent.click(await screen.findByRole("tab", { name: /Encore/ }));
  return { card: within(await screen.findByRole("article", { name: OFFER.title })), daemon, client };
}
/* Settings, on its Automation tab: the Settings rail has it open, and its page is the one showing. */
async function inSettingsAutomation() {
  expect((await screen.findByRole("tab", { name: "Automation" })).getAttribute("aria-selected")).toBe("true");
  expect(screen.getByRole("heading", { level: 1, name: "Settings" })).toBeTruthy();
  expect(screen.getByRole("tabpanel", { name: "Automation" }).hasAttribute("hidden")).toBe(false);
  expect(await screen.findByRole("region", { name: OFFER.handle })).toBeTruthy();
}
const offerRow = () => document.querySelector('[data-testid="inbox-row"][data-kind="media_offer"]');
const ruleSwitch = () => within(screen.getByRole("region", { name: OFFER.handle })).queryByRole("switch", { name: OFFER.rule_name });

it("opens Automation from the Inbox offer's link, and the offer's rule is not there until it is allowed", async () => {
  const { card } = await offerCard();
  fireEvent.click(card.getByRole("button", { name: /Automation/ }));
  await inSettingsAutomation();
  expect(ruleSwitch()).toBeNull();
});

it("allows the Inbox offer: it is dismissed for good, its rule joins Automation, and the count follows", async () => {
  const { card, daemon, client } = await offerCard();
  const total = automationData.rules.length;
  await waitFor(() => expect(card.getByRole("button", { name: /Automation/ }).textContent).toContain(String(total)));
  const disconnect = held<void>();
  vi.spyOn(client, "mediaServerSession").mockResolvedValue({ available: true, connected: true });
  vi.spyOn(client, "disconnectMediaServer").mockImplementationOnce(async () => {
    await disconnect.promise;
    throw new Error("Disconnect was refused");
  });
  const done = disconnectMediaServer(client).catch(() => undefined);
  try {
    await act(async () => {});
    expect(screen.queryByRole("article", { name: OFFER.title })).toBeNull();
  } finally {
    await act(async () => { disconnect.release(); await done; });
  }
  fireEvent.click(card.getByRole("button", { name: "Allow" }));
  await waitFor(() => expect(offerRow()).toBeNull());
  expect((await daemon.client().mediaAutomation()).offers).toEqual([]);

  // Settings › General counts it, and Automation lists it switched on
  cleanup();
  show({ screen: "settings", tab: "general" }, daemon);
  await waitFor(() => expect(screen.getByRole("button", { name: /Automation/ }).textContent).toContain(String(total + 1)));
  fireEvent.click(screen.getByRole("button", { name: /Automation/ }));
  await inSettingsAutomation();
  expect(ruleSwitch()!.getAttribute("aria-checked")).toBe("true");
});

it("keeps asking when the Inbox offer is declined: it is dismissed and no rule is added", async () => {
  const { card, daemon } = await offerCard();
  fireEvent.click(card.getByRole("button", { name: "Keep asking" }));
  await waitFor(() => expect(offerRow()).toBeNull());
  expect((await daemon.client().mediaAutomation()).offers).toEqual([]);
  cleanup();
  show({ screen: "settings", tab: "general" }, daemon);
  await waitFor(() => expect(screen.getByRole("button", { name: /Automation/ }).textContent).toContain(String(automationData.rules.length)));
});

it("holds the offer back while Media is off", async () => {
  show({ screen: "inbox" });
  await screen.findByRole("region", { name: "Inbox" });
  expect(offerRow()).toBeNull();
});

it("falls back to General when Media is off, for a route or a history entry that still names Automation", async () => {
  // a route straight to Automation with Media off
  show({ screen: "settings", tab: "automation" });
  expect((await screen.findByRole("tab", { name: "General" })).getAttribute("aria-selected")).toBe("true");
  expect(screen.queryByRole("tab", { name: "Automation" })).toBeNull();
  expect(screen.queryByRole("switch", { name: OFFER.rule_name })).toBeNull();
  expect(screen.queryByRole("region", { name: OFFER.handle })).toBeNull();
  cleanup();

  // Media on, Automation open, then Media turned off while the route still names Automation
  localStorage.setItem(MEDIA_KEY, "1");
  show({ screen: "settings", tab: "automation" });
  await inSettingsAutomation();
  const { setMediaEnabled } = await import("./enabled");
  await act(() => setMediaEnabled(false));
  await waitFor(() => expect(screen.getByRole("tab", { name: "General" }).getAttribute("aria-selected")).toBe("true"));
  expect(screen.queryByRole("tab", { name: "Automation" })).toBeNull();
  expect(screen.queryByRole("region", { name: automationData.accounts[0].name })).toBeNull();
});

it("offers a launch for a dated story on Today: Not a launch puts it away, Set up makes it only when saved", async () => {
  localStorage.setItem(MEDIA_KEY, "1");
  const daemon = mediaDaemon();
  const offer = (id: string, name: string) => ({ id, name, launchAt: "2026-12-18T18:00:00+00:00", dateLabel: "", about: "", pageUrl: "" });
  daemon.mediaToday = { ...daemon.mediaToday, launchOffers: [offer("cupping", "Cupping night"), offer("tasting", "Tasting")] };
  show({ screen: "media", view: "today" }, daemon);

  const offers = await screen.findByRole("list", { name: "Launch offers" });
  const row = (id: string) => offers.querySelector(`[data-offer="${id}"]`) as HTMLElement;
  fireEvent.click(within(row("cupping")).getByRole("button", { name: "Not a launch" }));
  await waitFor(() => expect(row("cupping")).toBeNull());
  expect(daemon.mediaLaunchOfferDecisions).toEqual(["cupping"]);
  expect(daemon.mediaLaunches).toEqual([]);

  fireEvent.click(within(row("tasting")).getByRole("button", { name: "Set up" }));
  const form = screen.getByRole("dialog", { name: "New launch" });
  expect((within(form).getByPlaceholderText("Winter Blend") as HTMLInputElement).value).toBe("Tasting");
  expect(daemon.mediaLaunches).toEqual([]);
  await act(async () => { fireEvent.click(within(form).getByRole("button", { name: "Create launch" })); });
  expect(daemon.mediaLaunches.map((l) => [l.name, l.origin])).toEqual([["Tasting", "offer"]]);
  // the new launch opens in Launches
  expect((await screen.findByRole("heading", { level: 1, name: /Tasting/ }))).toBeTruthy();
});
