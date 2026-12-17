import { connectDaemon, renderApp } from "../test/harness";
import { act, cleanup, fireEvent, screen, waitFor, within } from "@testing-library/react";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import App from "../App";
import type { SessionDTO } from "../api/schema";
import { ONBOARDED_KEY } from "../api/providers";
import { FakeDaemon } from "../test/fakeDaemon";
import { REPO, root } from "../test/fixtures";
import { MEDIA_KEY } from "./enabled";

vi.mock("../components/PtyTerminal", () => import("../test/panes"));

beforeEach(() => {
  localStorage.clear();
  localStorage.setItem(ONBOARDED_KEY, "1");
});
afterEach(cleanup);

const session: SessionDTO = { id: "sup1", workspace_id: "proj", profile: "supervisor", status: "idle", mode: "interactive", created_at: Date.now() / 1000 - 600, goal: "Ship ls --json" };

function show(route: Parameters<typeof App>[0]["initialRoute"]) {
  const daemon = new FakeDaemon({ repos: [{ repo_root: REPO, name: "proj" }], sessions: [session], workspaces: [root] });
  daemon.mediaOn = localStorage.getItem(MEDIA_KEY) === "1";   // the engine's switch, as the test set it
  const { client, store, sync } = connectDaemon(daemon);
  renderApp(<App store={store} client={client} refresh={sync.refresh} initialRoute={route} />);
}

function open(route: Parameters<typeof App>[0]["initialRoute"]) {
  show(route);
  return screen.findByRole("complementary", { name: "Sidebar" });
}

it("keeps Media out of the app while its switch is off, even on its route", async () => {
  const side = await open({ screen: "media" });
  expect(within(side).queryByTestId("media-link")).toBeNull();
  expect(document.querySelector("[data-media]")).toBeNull();
});

it("turns on from Settings › General: Media shows in the sidebar and its views open, and turning it off hides it again", async () => {
  const side = await open({ screen: "settings", tab: "general" });
  const media = await screen.findByRole("switch", { name: "Media" });
  expect(media.getAttribute("aria-checked")).toBe("false");
  expect(within(side).queryByTestId("media-link")).toBeNull();

  // on, then off, then on again: the sidebar's link follows the switch each time
  fireEvent.click(media);
  await waitFor(() => expect(media.getAttribute("aria-checked")).toBe("true"));
  expect(within(side).queryByTestId("media-link")).toBeTruthy();
  fireEvent.click(media);
  await waitFor(() => expect(media.getAttribute("aria-checked")).toBe("false"));
  expect(within(side).queryByTestId("media-link")).toBeNull();
  fireEvent.click(media);
  await waitFor(() => expect(media.getAttribute("aria-checked")).toBe("true"));
  fireEvent.click(within(side).getByRole("button", { name: "← Sessions" }));
  fireEvent.click(await within(side).findByTestId("media-link"));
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

it("searches what Media holds from its sidebar, and a hit opens the view it lives in", async () => {
  localStorage.setItem(MEDIA_KEY, "1");
  show({ screen: "media" });
  const media = await screen.findByRole("complementary", { name: "Media sidebar" });
  fireEvent.change(within(media).getByRole("searchbox", { name: "Search Media" }), { target: { value: "uploads" } });
  fireEvent.click(within(await screen.findByRole("listbox", { name: "Search results" })).getByRole("button", { name: /Uploads/ }));
  expect(within(media).getByRole("button", { name: /Sources/ }).getAttribute("aria-current")).toBe("page");
  expect(screen.queryByRole("listbox", { name: "Search results" })).toBeNull();
  // the hit itself is the selected source, not the view's default one
  expect(await screen.findByRole("complementary", { name: "Uploads rule" })).toBeTruthy();

  // the view stays mounted: a rule edited on the way is still there, and searching for the same source again
  // selects it again after another was picked by hand
  const search = () => within(media).getByRole("searchbox", { name: "Search Media" });
  fireEvent.change(screen.getByLabelText("Rule"), { target: { value: "Edited rule" } });
  fireEvent.click(screen.getByRole("button", { name: /Support inbox/ }));
  expect(screen.getByRole("complementary", { name: "Support inbox rule" })).toBeTruthy();
  fireEvent.change(search(), { target: { value: "uploads" } });
  fireEvent.click(within(await screen.findByRole("listbox", { name: "Search results" })).getByRole("button", { name: /Uploads/ }));
  expect(await screen.findByRole("complementary", { name: "Uploads rule" })).toBeTruthy();
  expect((screen.getByLabelText("Rule") as HTMLInputElement).value).toBe("Edited rule");

  // a reply is drawn on Today: the hit opens it there, selected
  fireEvent.change(within(media).getByRole("searchbox", { name: "Search Media" }), { target: { value: "replies drafted" } });
  fireEvent.click(within(await screen.findByRole("listbox", { name: "Search results" })).getByRole("button", { name: /replies drafted/ }));
  const reply = await screen.findByText("3 replies drafted", { selector: "li *" });
  expect(reply.closest("li")!.getAttribute("aria-current")).toBe("true");
});

it("shows Media's own sidebar in the Dev sidebar's place while Media is open, and the Dev sidebar again on going back", async () => {
  localStorage.setItem(MEDIA_KEY, "1");
  show({ screen: "media" });
  const media = await screen.findByRole("complementary", { name: "Media sidebar" });
  // one sidebar at a time: the Dev one is out of the way, and Media's nav is the only one on screen
  expect(screen.queryByRole("complementary", { name: "Sidebar" })).toBeNull();
  expect(screen.getAllByRole("navigation", { name: "Media" })).toHaveLength(1);
  expect(within(media).getByRole("button", { name: /Settings/ })).toBeTruthy();

  fireEvent.click(within(media).getByRole("button", { name: /Coldframe/ }));
  fireEvent.click(within(media).getByRole("menuitemradio", { name: "Dev" }));
  expect(await screen.findByRole("complementary", { name: "Sidebar" })).toBeTruthy();
  expect(screen.queryByRole("complementary", { name: "Media sidebar" })).toBeNull();
});

it("reads and writes through the daemon: the switch follows the engine, Sources loads from it, and only a changed rule is sent back", async () => {
  const daemon = new FakeDaemon({ repos: [{ repo_root: REPO, name: "proj" }], sessions: [session], workspaces: [root] });
  daemon.mediaOn = true;     // turned on in the engine (`brindle media on`), not in this app
  daemon.mediaRules["s4"] = "Only what the engine holds";     // not in the fixtures
  const { client, store, sync } = connectDaemon(daemon);
  renderApp(<App store={store} client={client} refresh={sync.refresh} initialRoute={{ screen: "media", view: "sources" }} />);
  expect(await screen.findByRole("complementary", { name: "coldframe/next rule" })).toBeTruthy();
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
  fireEvent.change(rule, { target: { value: "Ask me each time" } });
  fireEvent.blur(rule);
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
  const { syncMediaEnabled, setMediaEnabled, mediaEnabled } = await import("./enabled");
  localStorage.clear();

  // the first read saw off; a later one, after a change from a terminal, saw on and answers first
  const first = held<{ enabled: boolean }>();
  const second = held<{ enabled: boolean }>();
  const answers = [first.promise, second.promise];
  client.mediaSwitch = () => answers.shift()!;
  const a = syncMediaEnabled(client);
  const b = syncMediaEnabled(client);
  second.release({ enabled: true });
  await b;
  first.release({ enabled: false });
  await a;
  expect(mediaEnabled()).toBe(true);

  // A read begun before the write can return its old value after the write completes.
  const oldRead = held<{ enabled: boolean }>();
  client.mediaSwitch = () => oldRead.promise;
  const stale = syncMediaEnabled(client);

  // A read begun while the write is pending is never sent.
  const put = held<{ enabled: boolean }>();
  let reads = 0;
  client.mediaSwitch = async () => { reads++; return { enabled: true }; };
  client.setMediaSwitch = () => put.promise;
  const write = setMediaEnabled(false, client);
  await syncMediaEnabled(client);
  expect(reads).toBe(0);
  put.release({ enabled: false });
  await write;
  expect(mediaEnabled()).toBe(false);
  oldRead.release({ enabled: true });
  await stale;
  expect(mediaEnabled()).toBe(false);
});
