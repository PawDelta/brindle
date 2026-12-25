import { connectDaemon, renderApp } from "../../test/harness";
import { act, cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import App from "../../App";
import { ONBOARDED_KEY } from "../../api/providers";
import type { Route } from "../../routes";
import { FakeDaemon } from "../../test/fakeDaemon";
import { holdMediaWrite } from "../../test/mediaSession";
import { REPO, root } from "../../test/fixtures";
import { MEDIA_KEY } from "../enabled";
import { MediaScreen } from "../MediaScreen";
import { PAUSES, SETUP } from "./fixtures";
import { SetupView, type SetupResult } from "./SetupView";
import { DeepLinkInbox } from "../../lib/deeplink";

vi.mock("../../components/PtyTerminal", () => import("../../test/panes"));
vi.mock("../../api/open", async (original) => ({ ...await original<typeof import("../../api/open")>(), openExternal: async () => {} }));

beforeEach(() => {
  localStorage.clear();
  localStorage.setItem(ONBOARDED_KEY, "1");
  localStorage.setItem(MEDIA_KEY, "1");
});
afterEach(cleanup);

/* Media open on `route`, against a fake engine: what the screens show is what the engine holds. */
function open(daemon: FakeDaemon, initialRoute: Route = { screen: "media" }, deepLinks?: DeepLinkInbox) {
  daemon.mediaOn = true;
  const { client, store, sync } = connectDaemon(daemon);
  renderApp(<App store={store} client={client} refresh={sync.refresh} initialRoute={initialRoute} deepLinks={deepLinks} />);
}

const newDaemon = () => new FakeDaemon({ repos: [{ repo_root: REPO, name: "proj" }], sessions: [], workspaces: [root] });
const title = () => document.querySelector("[data-media] h1")?.textContent ?? "";
const paused = () => document.querySelectorAll("[data-media] [data-state=\"paused\"]").length;

it("saves the whole of Set up in the engine before it lands on Today, and reopening Media finds it saved", async () => {
  const daemon = newDaemon();
  daemon.mediaNoAccounts = true;
  daemon.mediaOfficial = [];
  let nudge = () => {};
  const waiting: string[] = [];
  const links = new DeepLinkInbox({ take: async () => waiting.splice(0), subscribe: async (on) => { nudge = on; } });
  let sequence = 0;
  let current = "";
  const code = `${"a".repeat(64)}~${"/".repeat(2048)}`;
  const arrive = (raw: string) => act(async () => { waiting.push(raw); nudge(); });
  daemon.mediaConnectRoute = (_method, path, body) => {
    if (path.endsWith("/bluesky")) {
      current = String(++sequence).padStart(43, "s");
      return Response.json({ authorize_url: "https://network.example/login?request_uri=urn%3Apar%3Aexample", expires_at: Math.ceil(Date.now() / 1000) + 60, state: current, session: "session" });
    }
    if (body.state !== current || body.code !== code) return Response.json({ error: { code: "invalid_state" } }, { status: 400 });
    const handle = sequence === 1 ? "@acme.bsky.social" : "@acme-beans.bsky.social";
    const account = { account_id: `bluesky:${sequence}`, platform: "bluesky" as const, handle, status: "connected" as const };
    daemon.mediaOfficial!.push(account);
    return Response.json({ account });
  };
  open(daemon, undefined, links);

  await screen.findByRole("heading", { level: 1, name: "Set up" });
  const start = screen.getByRole("button", { name: /Start drafting/ }) as HTMLButtonElement;
  // nothing to draft for until an account is connected
  expect(start.disabled).toBe(true);
  expect(screen.getByRole("complementary", { name: "Preview" }).querySelector("[data-empty]")).toBeTruthy();
  const connect = screen.getByRole("button", { name: /Continue with Bluesky/ });
  fireEvent.click(connect);
  await waitFor(() => expect(screen.getByRole("status").getAttribute("data-connect-state")).toBe("waiting"));
  expect(start.disabled).toBe(true);
  const callback = `brindle://media/connect?state=${current}&code=${encodeURIComponent(code)}`;
  fireEvent.click(connect);
  await arrive(callback);
  await waitFor(() => expect(start.disabled).toBe(false));
  fireEvent.change(screen.getByLabelText("Feed or website address"), { target: { value: "acme.example/feed.xml" } });
  fireEvent.click(within(screen.getByRole("region", { name: "Sources" })).getByRole("button", { name: "Add" }));

  // the engine refuses: Set up stays, and nothing is marked done
  daemon.mediaFailWrites = true;
  fireEvent.click(start);
  expect((await screen.findByRole("alert")).getAttribute("data-state")).toBe("error");
  expect(title()).toBe("Set up");
  expect(daemon.mediaSetup.done).toBe(false);

  daemon.mediaFailWrites = false;
  fireEvent.click(start);
  await waitFor(() => expect(title()).toMatch(/^Today/));
  expect(daemon.mediaSetup).toMatchObject({
    done: true, voice: "Plain", approve: true,
    accounts: [{ id: "bluesky-acme-bsky-social", platform: "bluesky", handle: "@acme.bsky.social" }],
    // only the address is sent: the engine says what it is from what it answers with
    sources: [{ kind: "site", name: "acme.example/feed.xml" }],
    samples: [],
  });

  // "reopen Media": a fresh app against the same engine is not asked to set up again, and Accounts lists what was saved
  cleanup();
  open(daemon, undefined, links);
  fireEvent.click(await screen.findByRole("button", { name: "Accounts" }));
  const list = await screen.findByRole("region", { name: "Bluesky" });
  expect(within(list).getAllByText("@acme.bsky.social").length).toBeGreaterThan(0);
  expect(screen.queryByRole("button", { name: "Set up" })).toBeNull();

  // Add account starts a new browser sign-in for the same network.
  fireEvent.click(screen.getByRole("button", { name: "Add account" }));
  const addAnother = await screen.findByRole("button", { name: "Add another Bluesky account" });
  const accountRow = within(addAnother.closest("li")!);
  fireEvent.click(addAnother);
  await waitFor(() => expect(accountRow.getByRole("status").getAttribute("data-connect-state")).toBe("waiting"));
  expect(accountRow.queryByText("@acme.bsky.social")).toBeNull();
  await arrive(`brindle://media/connect?state=${current}&code=${encodeURIComponent(code)}`);
  await screen.findByText("@acme-beans.bsky.social");
  fireEvent.click(screen.getByRole("button", { name: /Start drafting/ }));
  await waitFor(() => expect(daemon.mediaSetup.accounts.map((a) => a.handle)).toEqual(["@acme.bsky.social", "@acme-beans.bsky.social"]));
});

it("lets the person write their own first post and change a sample, and hands back what they typed", async () => {
  const onFinish = vi.fn<(result: SetupResult) => Promise<void>>(async () => {});
  render(<SetupView data={SETUP} onFinish={onFinish} onLater={() => {}} />);
  fireEvent.click(screen.getByRole("button", { name: /Sign in with X/ }));

  // the link card keeps its own words over its photo
  const card = SETUP.preview!.card;
  const shown = within(screen.getByRole("complementary", { name: "Preview" })).getByRole("img", { name: card.photo!.alt }).closest("[data-card]")!;
  expect(shown.textContent).toContain(card.big);
  for (const line of card.lines) expect(shown.textContent).toContain(line);

  // a sample is changed in place
  fireEvent.click(screen.getByRole("button", { name: /^Edit Our roaster runs/ }));
  fireEvent.change(screen.getByLabelText("Edit this post"), { target: { value: "We roast every Monday." } });
  fireEvent.click(screen.getByRole("button", { name: "Save" }));
  // and Escape leaves an edit without keeping it
  fireEvent.click(screen.getByRole("button", { name: /^Edit We roast every Monday/ }));
  fireEvent.change(screen.getByLabelText("Edit this post"), { target: { value: "Half a thought" } });
  fireEvent.keyDown(screen.getByLabelText("Edit this post"), { key: "Escape" });
  expect(screen.queryByLabelText("Edit this post")).toBeNull();

  // Write your own starts from the voice shown, and the preview follows the typing
  fireEvent.click(screen.getByRole("radio", { name: "Write your own" }));
  const box = screen.getByLabelText("Write the first post") as HTMLTextAreaElement;
  expect(box.value).toContain("Winter Blend is back");
  // cleared, there is nothing to apply: Start drafting waits for words
  fireEvent.change(box, { target: { value: "  " } });
  expect((screen.getByRole("button", { name: /Start drafting/ }) as HTMLButtonElement).disabled).toBe(true);
  fireEvent.change(box, { target: { value: "2.14 is out. Per-host metrics, finally." } });
  expect((screen.getByRole("button", { name: /Start drafting/ }) as HTMLButtonElement).disabled).toBe(false);
  expect(screen.getByRole("complementary", { name: "Preview" }).textContent).toContain("39 / 280");

  fireEvent.click(screen.getByRole("button", { name: /Start drafting/ }));
  await waitFor(() => expect(onFinish).toHaveBeenCalled());
  const result = onFinish.mock.calls[0][0];
  expect(result.voice).toBe("Plain");
  expect(result.samples.slice(0, 2).map((s) => s.text)).toEqual(["2.14 is out. Per-host metrics, finally.", "We roast every Monday."]);
});

it("keeps a banned phrase being typed when Enter is pressed in the emoji picker's search, which sits inside its form", async () => {
  const daemon = newDaemon();
  daemon.mediaNoAccounts = true;
  open(daemon);
  await screen.findByRole("heading", { level: 1, name: "Set up" });
  fireEvent.click(screen.getByRole("button", { name: "Advanced" }));
  const phrase = screen.getByLabelText("Add a phrase") as HTMLInputElement;
  fireEvent.change(phrase, { target: { value: "game" } });
  fireEvent.click(screen.getByRole("button", { name: "Add an emoji to the phrase" }));

  // the Enter is cancelled before the form behind the picker can take it as its own
  expect(fireEvent.keyDown(screen.getByLabelText("Search emoji"), { key: "Enter" })).toBe(false);
  expect(phrase.value).toBe("game");
  expect(screen.queryByRole("button", { name: "Remove game" })).toBeNull();
});

it("reopens on an unfinished Set up after a sign-in, and says when the account list can't be read again", async () => {
  const daemon = newDaemon();
  daemon.mediaNoAccounts = true;
  daemon.mediaOfficial = [{ account_id: "x:1", platform: "x", handle: "@acme", status: "connected" }];
  const state = (platform: string) => platform.padEnd(43, "s");
  daemon.mediaConnectRoute = (_method, path) => {
    if (path.endsWith("/finish")) {
      // as the server does: the account is saved before the login is confirmed
      const account = { account_id: "bluesky:1", platform: "bluesky" as const, handle: "@acme.bsky.social", status: "connected" as const };
      daemon.mediaOfficial!.push(account);
      return Response.json({ account });
    }
    return Response.json({ authorize_url: "https://network.example/login", expires_at: Math.ceil(Date.now() / 1000) + 60, state: state(path.split("/").at(-1)!), session: "session" });
  };
  let nudge = () => {};
  const waiting: string[] = [];
  open(daemon, undefined, new DeepLinkInbox({ take: async () => waiting.splice(0), subscribe: async (on) => { nudge = on; } }));

  await screen.findByRole("heading", { level: 1, name: "Set up" });
  for (const network of [/Continue with Bluesky/, /Continue with Facebook/]) {
    fireEvent.click(screen.getByRole("button", { name: network }));
    await waitFor(() => expect(screen.getByRole("status").getAttribute("data-connect-state")).toBe("waiting"));
  }
  daemon.mediaOfficialUnavailable = true;
  await act(async () => { waiting.push(`brindle://media/connect?state=${state("bluesky")}&code=accepted`); nudge(); });

  const warning = await screen.findByRole("alert");
  // the earlier login is kept without the list, and the later one still waits
  expect(screen.getByText("@acme.bsky.social")).toBeTruthy();
  expect(screen.getByRole("status").getAttribute("data-connect-state")).toBe("waiting");
  daemon.mediaOfficialUnavailable = false;
  fireEvent.click(within(warning.parentElement!).getByRole("button"));
  await waitFor(() => expect(screen.queryByRole("alert")).toBeNull());
  expect(screen.getAllByText("@acme.bsky.social")).toHaveLength(1);

  // disconnected since, and Encore opened again while the list can't be read: the old login doesn't bring it back
  cleanup();
  daemon.mediaOfficial = [];
  daemon.mediaOfficialUnavailable = true;
  open(daemon);
  await screen.findByRole("alert");
  expect(screen.queryByText("@acme.bsky.social")).toBeNull();
  expect((screen.getByRole("button", { name: /Start drafting/ }) as HTMLButtonElement).disabled).toBe(true);
});

it("opens Set up when the server can't be asked, and finds an account whose confirmation was lost", async () => {
  const daemon = newDaemon();
  daemon.mediaNoAccounts = true;
  daemon.mediaOfficial = [];
  daemon.mediaOfficialUnavailable = true;
  const state = "s".repeat(43);
  daemon.mediaConnectRoute = (_method, path) => {
    if (!path.endsWith("/finish")) return Response.json({ authorize_url: "https://network.example/login", expires_at: Math.ceil(Date.now() / 1000) + 60, state, session: "session" });
    daemon.mediaOfficial!.push({ account_id: "bluesky:1", platform: "bluesky", handle: "@acme.bsky.social", status: "connected" });
    return Response.json({ error: { code: "connect_unavailable" } }, { status: 502 });
  };
  let nudge = () => {};
  const waiting: string[] = [];
  open(daemon, undefined, new DeepLinkInbox({ take: async () => waiting.splice(0), subscribe: async (on) => { nudge = on; } }));

  await screen.findByRole("heading", { level: 1, name: "Set up" });
  const warning = await screen.findByRole("alert");
  daemon.mediaOfficialUnavailable = false;
  fireEvent.click(within(warning.parentElement!).getByRole("button"));
  await waitFor(() => expect(screen.queryByRole("alert")).toBeNull());

  fireEvent.click(screen.getByRole("button", { name: /Continue with Bluesky/ }));
  await waitFor(() => expect(screen.getByRole("status").getAttribute("data-connect-state")).toBe("waiting"));
  await act(async () => { waiting.push(`brindle://media/connect?state=${state}&code=accepted`); nudge(); });
  await screen.findByText("@acme.bsky.social");
  expect((screen.getByRole("button", { name: /Start drafting/ }) as HTMLButtonElement).disabled).toBe(false);
});

it("saves preferences for a finished setup with only a local account", async () => {
  const daemon = newDaemon();
  const accounts = [{ id: "legacy", platform: "bluesky" as const, handle: "@legacy" }];
  daemon.mediaSetup = { ...daemon.mediaSetup, accounts, done: true, voice: "Plain" };
  daemon.mediaOfficial = [];
  open(daemon, { screen: "media", view: "setup" });

  fireEvent.click(await screen.findByRole("radio", { name: "Warm" }));
  fireEvent.click(screen.getByRole("button", { name: /Start drafting/ }));

  await waitFor(() => expect(daemon.mediaSetup.voice).toBe("Warm"));
  expect(daemon.mediaSetup.accounts).toEqual(accounts);
});

it("resumes a paused account in the engine, and leaves it paused when the engine can't save", async () => {
  const daemon = newDaemon();
  daemon.mediaOfficial = [];
  daemon.mediaPauses = { a6: PAUSES.a6 };       // the demo pause, seeded here only
  open(daemon, { screen: "media", view: "accounts", item: "a6" });

  const resume = await screen.findByRole("button", { name: "Resume" });
  expect(screen.getByRole("region", { name: "Fernhill Coffee details" }).querySelector("[data-state=not-connected]")).toBeTruthy();
  fireEvent.click(resume);
  await waitFor(() => expect(title()).toMatch(/paused/));

  // choosing another account from the list opens that account's page (not a blank one), and back again
  const accountList = () => screen.getByRole("complementary", { name: "Accounts" });
  fireEvent.click(within(accountList()).getByRole("button", { name: /^X@fernhillcoffeeSending/ }));
  await waitFor(() => expect(title()).toBe("X is sending"));
  fireEvent.click(within(accountList()).getByRole("button", { name: /^LinkedInFernhill CoffeePaused/ }));
  await waitFor(() => expect(title()).toMatch(/LinkedIn is paused/));

  daemon.mediaFailWrites = true;
  fireEvent.click(screen.getByRole("button", { name: "Reconnect LinkedIn" }));
  expect((await screen.findByRole("alert")).getAttribute("data-state")).toBe("error");
  expect(title()).toMatch(/paused/);
  expect(daemon.mediaPauses.a6).toBeTruthy();

  daemon.mediaFailWrites = false;
  fireEvent.click(screen.getByRole("button", { name: "Reconnect LinkedIn" }));
  await waitFor(() => expect(title()).toBe("Accounts"));
  // the pause is gone from the engine and the choices went with it
  expect(daemon.mediaPauses).toEqual({});
  expect(daemon.mediaPauseWrites.at(-1)).toMatchObject({ id: "a6", paused: false, mode: "one", askAgain: true });
  expect(paused()).toBe(0);

  // pausing it again from the same pane is written to the engine before it shows
  fireEvent.click(screen.getByRole("button", { name: "Pause" }));
  fireEvent.click(await screen.findByRole("button", { name: "Pause LinkedIn" }));
  await waitFor(() => expect(title()).toMatch(/paused/));
  expect(daemon.mediaPauses.a6).toBeTruthy();

  // removed from the engine since that save: the next visit no longer lists it
  daemon.mediaSetup = { ...daemon.mediaSetup, accounts: [{ id: "other", platform: "x", handle: "@other" }] };
  fireEvent.click(screen.getByRole("button", { name: "Accounts" }));
  await screen.findByRole("region", { name: "@other details" });
  expect(screen.queryByText("Fernhill Coffee")).toBeNull();
});

it("keeps the alert when Pause all stops part-way, and shows what was saved", async () => {
  const daemon = newDaemon();
  daemon.mediaOfficial = [];
  daemon.mediaFailPauseAfter = 1;       // Pause all pauses a1 (the account on this page) first, then the second write fails
  open(daemon, { screen: "media", view: "pause", item: "a1" });

  const status = async () => (await screen.findByRole("region", { name: "Fernhill Coffee status" })).getAttribute("data-state");
  expect(await status()).toBe("sending");
  fireEvent.click(screen.getByRole("button", { name: "Pause all" }));
  expect((await screen.findByRole("alert")).getAttribute("data-state")).toBe("error");
  expect(Object.keys(daemon.mediaPauses)).toEqual(["a1"]);
  // this page's account was saved as paused, so the page is rebuilt as paused, and the alert is still on it
  await waitFor(async () => expect(await status()).toBe("paused"));
  expect(screen.getByRole("alert").getAttribute("data-state")).toBe("error");
});

it.each([false, true])("finishes Pause all only if the Encore session survives (disconnect fails: %s)", async (disconnectFails) => {
  const daemon = newDaemon();
  daemon.mediaOn = true;
  daemon.mediaOfficial = [];
  const path = "/v1/media/accounts/a1/pause";
  const { firstWrite, writes, disconnectAroundReply } = holdMediaWrite(daemon, path, disconnectFails);
  const client = daemon.client();
  render(<MediaScreen enabled client={client} view="pause" item="a1" />);

  fireEvent.click(await screen.findByRole("button", { name: "Pause all" }));
  await firstWrite;
  await disconnectAroundReply(client);

  if (disconnectFails) expect(Object.keys(daemon.mediaPauses)).toContain("a2");
  else {
    expect(writes).toEqual([path]);
    expect(Object.keys(daemon.mediaPauses)).toEqual(["a1"]);
  }
  expect(screen.queryByRole("alert")).toBeNull();
});

it("keeps Team in the engine: coverage is saved per person, a person who can't approve is refused, an invite is pending", async () => {
  const daemon = newDaemon();
  open(daemon, { screen: "media", view: "team" });
  const job = async (name: string) => (await screen.findByText(name)).closest("li")!;

  expect((await job("Posts from private sources")).getAttribute("data-covered")).toBe("no");
  fireEvent.click(screen.getByRole("button", { name: "Save coverage" }));      // the suggested choice: Noor approves
  await waitFor(() => expect(daemon.mediaTeam.coverage).toMatchObject({ choice: "approver", personId: "p2" }));
  // the launch shows who has it, and Saved belongs to that choice; the whole private-posts job is not covered by it
  await waitFor(() => expect(document.querySelector('[data-state="assigned"]')?.textContent).toContain("Noor Haddad"));
  expect(document.querySelector('[data-state="saved"]')).toBeTruthy();
  expect((await job("Posts from private sources")).getAttribute("data-covered")).toBe("no");
  fireEvent.click(screen.getByRole("radio", { name: /approves from the phone/ }));
  expect(document.querySelector('[data-state="saved"]')).toBeNull();
  fireEvent.click(screen.getByRole("radio", { name: /Let Noor approve/ }));
  expect(document.querySelector('[data-state="saved"]')).toBeTruthy();

  // an invite is recorded as pending, and no one pending can cover a launch
  fireEvent.click(screen.getByRole("button", { name: "Invite" }));
  // Escape puts the form away, and nothing is invited
  fireEvent.change(screen.getByLabelText("Email to invite"), { target: { value: "kit@coldframe.dev" } });
  fireEvent.keyDown(screen.getByLabelText("Email to invite"), { key: "Escape" });
  expect(screen.queryByLabelText("Email to invite")).toBeNull();
  expect(document.activeElement).toBe(screen.getByRole("button", { name: "Invite" }));
  // so does a click outside it
  fireEvent.click(screen.getByRole("button", { name: "Invite" }));
  fireEvent.click(document.body);
  expect(screen.queryByLabelText("Email to invite")).toBeNull();
  fireEvent.click(screen.getByRole("button", { name: "Invite" }));
  fireEvent.change(screen.getByLabelText("Email to invite"), { target: { value: "sam@coldframe.dev" } });
  fireEvent.click(screen.getByRole("button", { name: "Add" }));
  expect(await screen.findByText("Invite pending")).toBeTruthy();
  expect(daemon.mediaTeam.people.at(-1)).toMatchObject({ name: "sam@coldframe.dev", pending: true });

  // the engine checks the person on save: Noor steps down, and covering with her is refused
  fireEvent.change(screen.getByLabelText("Role for Noor Haddad"), { target: { value: "Viewer" } });
  await waitFor(() => expect(daemon.mediaTeam.people.find((p) => p.id === "p2")!.role).toBe("Viewer"));
  daemon.mediaTeam.coverage = null;
  fireEvent.click(screen.getByRole("radio", { name: /Let Noor approve/ }));
  fireEvent.click(screen.getByRole("button", { name: "Save coverage" }));
  expect((await screen.findByRole("alert")).getAttribute("data-state")).toBe("error");
  expect(daemon.mediaTeam.coverage).toBeNull();
});
